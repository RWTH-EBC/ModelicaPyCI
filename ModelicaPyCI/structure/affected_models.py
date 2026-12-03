"""
Models affected by the changes of a branch, for CI runs that test only changed models.

Changed classes, compared to the merge base with the main branch:
  - classes of changed or deleted .mo files (with their nested classes),
  - classes defined in changed package.mo files (the package itself is not counted, a
    changed package documentation does not affect its models),
  - models whose regression script (.mos) or reference result changed,
  - classes whose .mo file names a changed resource (e.g. modelica://<Library>/Resources/Data/...),
  - models removed from a whitelist (they are tested again).

Affected models are the changed classes and all examples that use one of them, also
through inheritance, redeclarations and media. The used classes of each example are
taken from OpenModelica (getUsedClassNames). If OpenModelica cannot resolve an example,
the example counts as affected.

The result is written to a JSON file. get_model_list (--changed-flag) and
reference_check (--changed-flag) use it instead of the changed files when the
environment variable CI_AFFECTED_MODELS contains its path.

Example:
    python -m ModelicaPyCI.structure.affected_models --library AixLib --main-branch main \
        --output ci/Configfiles/ci_affected_models.json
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
    """Changed classes (see module docstring) and the reason for each."""
    reasons = {}

    def add(name, reason):
        reasons.setdefault(name, reason)

    scripts = regression_scripts(library)
    reference_of = {f"{model.replace('.', '_')}.txt": model for model in scripts}
    mo_texts = None
    whitelist_dir = CI_CONFIG.get_dir_path("whitelist").as_posix()
    for status, path in files:
        name = class_of_file(path, library)
        if name is not None:
            if path.endswith("/package.mo"):
                if status == "D" or not Path(path).is_file():
                    add(name, f"{path} deleted")
                    continue
                text = Path(path).read_text(encoding="utf-8", errors="ignore")
                for nested in nested_classes(text, name.split(".")[-1]):
                    add(f"{name}.{nested}", f"defined in {path}")
            else:
                add(name, f"{path} {'deleted' if status == 'D' else 'changed'}")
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
        if path.startswith(f"{library}/Resources/"):
            # data files: classes whose .mo file names the resource
            if mo_texts is None:
                mo_texts = {cls: file.read_text(encoding="utf-8", errors="ignore")
                            for cls, file in model_files(library).items()}
            for cls, text in mo_texts.items():
                if path in text:
                    add(cls, f"uses resource {path}")
            continue
        if path.startswith(f"{whitelist_dir}/") and path.endswith(".txt") and status != "D":
            try:
                old = set(git("show", f"{base}:{path}").split())
            except subprocess.CalledProcessError:
                old = set()
            for model in sorted(old - read_list(Path(path))):
                if model.startswith(f"{library}."):
                    add(model, f"removed from {path}")
    return reasons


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


def affected_examples(library: str, changed: set):
    """Examples that use a changed class, and the examples OpenModelica could not resolve."""
    from ModelicaPyCI.unittest.om_check import start_omc_session

    candidates = examples(library)
    if not changed or not candidates:
        return [], []
    omc = start_omc_session()
    logger.info("OpenModelica %s", omc.sendExpression("getVersion()"))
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
    for title, key in (("Changed classes", "changed_classes"), ("Affected examples", "simulate")):
        items = result[key]
        if items:
            lines += ["<details>", f"<summary>{title} ({len(items)})</summary>", ""]
            if key == "changed_classes":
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
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    base, files = changed_files(args.main_branch)
    reasons = changed_classes(files, base, args.library)
    changed = set(reasons)
    logger.info("%d changed files, %d changed classes", len(files), len(changed))
    simulate, unresolved = affected_examples(args.library, changed)
    existing = set(model_files(args.library))
    check = sorted({name for name in changed if name in existing} | set(simulate))
    result = {
        "main_branch": args.main_branch,
        "base": base,
        "changed_files": [path for _, path in files],
        "changed_classes": dict(sorted(reasons.items())),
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
