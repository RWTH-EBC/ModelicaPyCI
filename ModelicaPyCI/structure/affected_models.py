"""
Models affected by the changes of a branch, for CI runs that test only changed models.

Changed classes, compared to the merge base with the main branch:
  - classes of changed or deleted .mo files (with their nested classes); if only the
    documentation or comments of a class changed, only the class itself is checked,
  - changed package.mo files: the package with all its classes, unless only the
    documentation or comments changed (then nothing is tested); for the top-level
    package.mo of the library, changes of its annotation (version, conversion, uses)
    select no model either,
  - models whose regression script (.mos) or reference result changed,
  - classes that name a changed resource: the full path (modelica://<Library>/Resources/...),
    the file name, or the folder of the resource in a string (e.g. a path built from a
    folder and a file name parameter). Documentation images (Resources/Images) are not
    tested.
  - models removed from a whitelist (they are tested again).
Changes that select no model (e.g. a resource no model names) are listed in the summary;
they are tested by the full CI.

Affected models are the changed classes and all examples that use one of them, also
through inheritance, redeclarations and media. The used classes of each example are
taken from OpenModelica (getUsedClassNames). If OpenModelica cannot resolve an example,
the example counts as affected.

The result is written to a JSON file. get_model_list (--changed-flag) and
reference_check (--changed-flag) use it instead of the changed files when the
environment variable CI_AFFECTED_MODELS contains its path.

Libraries the library uses (e.g. AixLib and IBPSA for BESMod) are loaded in OpenModelica
before the library with --load-libraries. Libraries of the OpenModelica package manager
(Modelica, SDF, ...) are loaded through the uses annotations. If a dependency cannot be
loaded, the examples that use it cannot be resolved and count as affected.

Example:
    python -m ModelicaPyCI.structure.affected_models --library AixLib --main-branch main \
        --output ci/Configfiles/ci_affected_models.json
    python -m ModelicaPyCI.structure.affected_models --library BESMod --main-branch main \
        --load-libraries installed_dependencies/IBPSA/IBPSA/package.mo \
        installed_dependencies/AixLib/AixLib/package.mo
"""
import argparse
import json
import os
import re
import subprocess
import time
from pathlib import Path

from ModelicaPyCI.load_global_config import CI_CONFIG
from ModelicaPyCI.utils import logger, _get_commit_of_remote_branch

CLASS_DEFINITION = re.compile(
    r"^\s*(?:(?:encapsulated|partial|replaceable|redeclare|final|expandable|impure|pure|"
    r"operator|inner|outer)\s+)*"
    r"(?:model|block|connector|record|type|function|package|class)\s+(\w+)",
    re.MULTILINE
)


STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
COMMENT = re.compile(r'//[^\n]*|/\*.*?\*/', re.DOTALL)


def without_documentation(text: str, keyword: str = "Documentation"):
    """
    Text of a .mo file without comments, <keyword>(...) (Documentation or the whole
    annotation) and whitespace, to find changes that only affect the documentation.
    """
    # Comments outside of strings
    parts, last = [], 0
    for match in STRING.finditer(text):
        parts.append(COMMENT.sub("", text[last:match.start()]))
        parts.append(match.group(0))
        last = match.end()
    parts.append(COMMENT.sub("", text[last:]))
    text = "".join(parts)
    # Documentation(...) with nested parentheses, strings may contain parentheses
    result, i = [], 0
    for match in re.finditer(rf"\b{keyword}\s*\(", text):
        if match.start() < i:
            continue
        result.append(text[i:match.start()])
        depth, j = 0, match.end() - 1
        while j < len(text):
            char = text[j]
            if char == '"':
                end = STRING.match(text, j)
                j = end.end() if end else j + 1
                continue
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        if keyword == "annotation":
            # the ";" of an annotation statement ("annotation (...);")
            k = j
            while k < len(text) and text[k].isspace():
                k += 1
            if k < len(text) and text[k] == ";":
                j = k + 1
        i = j
    result.append(text[i:])
    return re.sub(r"\s+", "", "".join(result))


def only_documentation_changed(path: str, base: str, keyword: str = "Documentation"):
    """True if the file differs from its version in base only in documentation or comments."""
    try:
        old = git("show", f"{base}:{path}")
    except subprocess.CalledProcessError:
        return False  # new file
    new = Path(path).read_text(encoding="utf-8", errors="ignore")
    return without_documentation(old, keyword) == without_documentation(new, keyword)


def resource_users(path: str, library: str, mo_texts: dict):
    """Classes whose .mo file names the resource: full path, file name or its folder."""
    name = Path(path).name
    folders = [f"{parent.as_posix()}/" for parent in Path(path).parents
               if parent.as_posix().startswith(f"{library}/Resources/") and parent.as_posix() != f"{library}/Resources"]
    users = []
    for cls, text in mo_texts.items():
        if path in text:
            users.append(cls)
            continue
        for literal in STRING.findall(text):
            literal = literal.replace("\\\\", "/").split("://", 1)[-1]
            if len(name) >= 5 and (literal == name or literal.endswith(f"/{name}")):
                users.append(cls)
                break
            # folder in a path built with string concatenation, e.g. ".../WeatherData/" + fileName
            if literal.endswith("/") and literal in folders:
                users.append(cls)
                break
    return users


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def changed_files(main_branch: str):
    """(status, path) of the files changed since the merge base with origin/<main_branch>."""
    main_commit = _get_commit_of_remote_branch(main_branch)
    base = git("merge-base", main_commit, "HEAD").strip()
    lines = git("diff", "--name-status", "--no-renames", base, "HEAD").splitlines()
    files = []
    for line in lines:
        status, _, path = line.partition("\t")
        files.append((status[:1], path.strip()))
    return base, files


def class_of_file(path: str, library: str):
    """Modelica class of a .mo file of the library, None for other files."""
    if not (path.startswith(f"{library}/") and path.endswith(".mo")):
        return None
    parts = path[:-3].split("/")
    if parts[-1] == "package":
        parts = parts[:-1]
    return ".".join(parts)


def nested_classes(text: str, own_name: str):
    """Names of classes defined in a package.mo, without the package itself."""
    return sorted({name for name in CLASS_DEFINITION.findall(text) if name != own_name})


def regression_scripts(library: str):
    """Model -> path of its regression script (Resources/Scripts/Dymola)."""
    root = Path(library, "Resources", "Scripts", "Dymola")
    scripts = {}
    for script in root.rglob("*.mos"):
        rel = script.relative_to(root).with_suffix("")
        scripts[".".join((library, *rel.parts))] = script
    return scripts


def model_files(library: str):
    """Class name -> file for all .mo files of the library (package.mo as package)."""
    files = {}
    for path in Path(library).rglob("*.mo"):
        name = class_of_file(path.as_posix(), library)
        if name is not None:
            files[name] = path
    return files


def read_list(path: Path):
    if not path.is_file():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
            if line.strip()}


def changed_classes(files: list, base: str, library: str):
    """
    Changed classes (see module docstring) and the reason for each, classes that are only
    checked (documentation changed) and changes that select no model.
    """
    reasons, check_only, not_tested = {}, {}, {}

    def add(name, reason):
        reasons.setdefault(name, reason)

    scripts = regression_scripts(library)
    reference_of = {f"{model.replace('.', '_')}.txt": model for model in scripts}
    mo_texts = None
    whitelist_dir = CI_CONFIG.get_dir_path("whitelist").as_posix()
    for status, path in files:
        name = class_of_file(path, library)
        if name is not None:
            if status == "D" or not Path(path).is_file():
                add(name, f"{path} deleted")
            elif status == "M" and path == f"{library}/package.mo" and only_documentation_changed(
                    path, base, keyword="annotation"):
                # version, conversion scripts, uses: would select every model of the library
                not_tested[path] = "only the annotation of the library (version, conversion, uses) changed"
            elif status == "M" and only_documentation_changed(path, base):
                if path.endswith("/package.mo"):
                    not_tested[path] = "only documentation or comments changed"
                else:
                    check_only[name] = f"only documentation or comments of {path} changed"
            elif path.endswith("/package.mo"):
                # constants, types or nested classes of the package: all users of the package
                add(name, f"{path} changed")
                text = Path(path).read_text(encoding="utf-8", errors="ignore")
                for nested in nested_classes(text, name.split(".")[-1]):
                    add(f"{name}.{nested}", f"defined in {path}")
            else:
                add(name, f"{path} {'added' if status == 'A' else 'changed'}")
            continue
        if path.startswith(f"{library}/Resources/Scripts/Dymola/") and path.endswith(".mos"):
            rel = Path(path).relative_to(Path(library, "Resources", "Scripts", "Dymola")).with_suffix("")
            add(".".join((library, *rel.parts)), f"regression script {path} changed")
            continue
        if path.startswith(f"{library}/Resources/ReferenceResults/"):
            model = reference_of.get(Path(path).name)
            if model is not None:
                add(model, f"reference result {path} changed")
            continue
        if path.startswith(f"{library}/Resources/Images/"):
            not_tested[path] = "documentation image"
            continue
        if path.startswith(f"{library}/Resources/"):
            # data files: classes whose .mo file names the resource
            if mo_texts is None:
                mo_texts = {cls: file.read_text(encoding="utf-8", errors="ignore")
                            for cls, file in model_files(library).items()}
            users = resource_users(path, library, mo_texts)
            for cls in users:
                add(cls, f"uses resource {path}")
            if not users:
                not_tested[path] = "resource not named in any model"
            continue
        if path.startswith(f"{whitelist_dir}/") and path.endswith(".txt") and status != "D":
            try:
                old = set(git("show", f"{base}:{path}").split())
            except subprocess.CalledProcessError:
                old = set()
            for model in sorted(old - read_list(Path(path))):
                if model.startswith(f"{library}."):
                    add(model, f"removed from {path}")
            continue
        if not path.startswith(f"{library}/"):
            continue  # e.g. CI configuration
        not_tested.setdefault(path, "no model selected for this file")
    for name in list(check_only):
        if name in reasons:
            del check_only[name]
    return reasons, check_only, not_tested


def examples(library: str):
    """Examples of the library (as get_models with simulate_flag), without IBPSA copies."""
    ibpsa = read_list(CI_CONFIG.get_file_path("whitelist", "ibpsa_file"))
    result = []
    for name, file in model_files(library).items():
        if file.name == "package.mo" or name in ibpsa:
            continue
        text = file.read_text(encoding="utf-8", errors="ignore")
        if any("extends" in line and "Modelica.Icons.Example" in line for line in text.splitlines()):
            result.append(name)
    return sorted(result)


def uses_changed(used: set, changed: set):
    for name in used:
        if name in changed:
            return True
        parts = name.split(".")
        # nested class of a changed class, e.g. Medium of a changed package
        for i in range(len(parts) - 1, 1, -1):
            if ".".join(parts[:i]) in changed:
                return True
    return False


def load_dependencies(omc, package_mos: list):
    """Load the libraries the library uses (package.mo files). Failures only warn."""
    for package_mo in package_mos:
        path = Path(package_mo).resolve()
        if not path.is_file():
            logger.warning("Dependency %s does not exist, the examples using it count as affected.", package_mo)
            continue
        start = time.time()
        if omc.sendExpression(f'loadFile("{path.as_posix()}")') is True:
            logger.info("Loaded %s (%.0f s)", path.parent.name, time.time() - start)
        else:
            logger.warning("Loading %s failed, the examples using it count as affected: %s",
                           package_mo, omc.sendExpression("getErrorString()"))
        omc.sendExpression("getErrorString()")


def affected_examples(library: str, changed: set, dependencies: list = None):
    """Examples that use a changed class, and the examples OpenModelica could not resolve."""
    from ModelicaPyCI.unittest.om_check import start_omc_session

    candidates = examples(library)
    if not changed or not candidates:
        return [], []
    omc = start_omc_session()
    logger.info("OpenModelica %s", omc.sendExpression("getVersion()"))
    load_dependencies(omc, dependencies or [])
    package_mo = Path(library, "package.mo").resolve().as_posix()
    if omc.sendExpression(f'loadFile("{package_mo}")') is not True:
        logger.error("Loading %s failed: %s", package_mo, omc.sendExpression("getErrorString()"))
        exit(1)
    omc.sendExpression("getErrorString()")
    affected, unresolved = [], []
    start = time.time()
    for i, model in enumerate(candidates, 1):
        try:
            used = omc.sendExpression(f"getUsedClassNames({model})")
        except Exception as err:
            used = None
            logger.warning("getUsedClassNames(%s) failed: %s", model, err)
        omc.sendExpression("getErrorString()")
        if not used:
            unresolved.append(model)
            affected.append(model)
        elif model in changed or uses_changed(set(used), changed):
            affected.append(model)
        if i % 100 == 0:
            logger.info("%d of %d examples analysed (%.0f s)", i, len(candidates), time.time() - start)
    try:
        omc.sendExpression("quit()")
    except Exception:
        pass
    logger.info("%d examples analysed in %.0f s", len(candidates), time.time() - start)
    return sorted(affected), sorted(unresolved)


def write_summary(path: Path, result: dict):
    lines = [
        "### Models affected by the changes of this branch",
        "",
        f"Compared to `{result['main_branch']}` (merge base `{result['base'][:8]}`): "
        f"**{len(result['changed_classes'])}** changed classes, "
        f"**{len(result['simulate'])}** affected examples, **{len(result['check'])}** models to check.",
        "",
    ]
    if result["unresolved"]:
        lines += [f"{len(result['unresolved'])} examples could not be resolved by OpenModelica "
                  "and are tested as well.", ""]
    if result["not_tested"]:
        lines += [f"{len(result['not_tested'])} changed files select no model, the full CI tests them:", ""]
        lines += [f"- `{path}`: {reason}" for path, reason in result["not_tested"].items()]
        lines.append("")
    for title, key in (("Changed classes", "changed_classes"), ("Only checked (documentation changed)", "check_only"),
                       ("Affected examples", "simulate")):
        items = result[key]
        if items:
            lines += ["<details>", f"<summary>{title} ({len(items)})</summary>", ""]
            if isinstance(items, dict):
                lines += [f"- `{name}`: {reason}" for name, reason in items.items()]
            else:
                lines += [f"- `{name}`" for name in items]
            lines += ["", "</details>", ""]
    with open(path, "a", encoding="utf-8") as file:
        file.write("\n".join(lines) + "\n")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--library", required=True)
    parser.add_argument("--main-branch", required=True, help="Compare with origin/<main-branch>")
    parser.add_argument("--output", default=None,
                        help="JSON file (default: ci_affected_models.json in the ci_files folder)")
    parser.add_argument("--summary-file", default=None, help="Append a Markdown summary, e.g. $GITHUB_STEP_SUMMARY")
    parser.add_argument("--load-libraries", nargs="*", default=[],
                        help="package.mo files of libraries the library uses, loaded before it")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    base, files = changed_files(args.main_branch)
    reasons, check_only, not_tested = changed_classes(files, base, args.library)
    changed = set(reasons)
    logger.info("%d changed files, %d changed classes, %d only checked, %d select no model",
                len(files), len(changed), len(check_only), len(not_tested))
    for path, reason in not_tested.items():
        logger.info("Not tested: %s (%s)", path, reason)
    simulate, unresolved = affected_examples(args.library, changed, args.load_libraries)
    existing = set(model_files(args.library))
    check = sorted({name for name in changed | set(check_only) if name in existing} | set(simulate))
    result = {
        "main_branch": args.main_branch,
        "base": base,
        "changed_files": [path for _, path in files],
        "changed_classes": dict(sorted(reasons.items())),
        "check_only": dict(sorted(check_only.items())),
        "not_tested": dict(sorted(not_tested.items())),
        "check": check,
        "simulate": simulate,
        "unresolved": unresolved,
    }
    output = Path(args.output) if args.output else CI_CONFIG.get_dir_path("ci_files").joinpath(
        "ci_affected_models.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    logger.info("%d models to check, %d examples to simulate, written to %s",
                len(check), len(simulate), output)
    if args.summary_file:
        write_summary(Path(args.summary_file), result)
