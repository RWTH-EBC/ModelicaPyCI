"""
Conversion check: changes of the public interface of a Modelica library compared to the main
branch, which may break models of users, and a first draft of the conversion script for them.

Compared are the merge base with origin/<main branch> and HEAD (as in affected_models):
- classes that were removed or moved (git rename detection, whole packages collapsed),
- public components (parameters, connectors, sub-models) that were removed or changed their type,
- new public parameters without a default value (existing instances and records extending the
  class would miss a value),
also for classes of the library that inherit such a change through extends.

The draft (Convert<Library>_from_<old>_to_<new>_draft.mos in the result folder) contains
- convertClass for moved classes and packages,
- convertModifiers that remove modifiers of removed parameters (the model loads, but check the
  behaviour), with a commented convertElement if a new parameter of the same type looks like
  the renamed one,
- TODO comments for everything that needs a decision (removed classes, connectors, parameters
  without default value).
Class names are those before the conversion, as Dymola applies the script to the old models.
If the conversion script of this version exists already, only changes it does not mention yet
go into the draft.

The Modelica code is read with a simple parser, not with a Modelica tool: one class per file,
extends within the library are followed, imports are not. The result is a starting point that
the developer checks, not a complete conversion.

Example:
    python -m ModelicaPyCI.structure.conversion_check --library AixLib --main-branch main \\
        --page-url https://rwth-ebc.github.io/AixLib/my_branch
"""
import argparse
import difflib
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from ModelicaPyCI.utils import logger

RESULT_SUBDIR = "conversion"
SUMMARY_FILE = "conversion_summary.md"
MAX_TABLE_ROWS = 60

# ---------------------------------------------------------------------------
# Reading Modelica code
# ---------------------------------------------------------------------------
_PREFIXES = {"redeclare", "final", "inner", "outer", "replaceable", "parameter", "constant",
             "input", "output", "flow", "stream", "discrete", "each"}
_CLASS_KINDS = {"model", "block", "record", "connector", "package", "function", "class", "type",
                "operator", "expandable", "partial", "encapsulated", "pure", "impure"}
_NOT_A_TYPE = {"extends", "import", "connect", "if", "for", "when", "while", "assert", "end",
               "within", "der", "reinit", "terminate", "else", "elseif", "return", "break"}
_SECTION = re.compile(r"^(public|protected|initial equation|initial algorithm|equation|algorithm)\b\s*")
_HEADER = re.compile(r"^(?:within\s+[\w.]*\s*)?((?:(?:partial|encapsulated|expandable|operator|pure|impure)\s+)*)"
                     r"(model|block|record|connector|package|function|class|type)\s+(\w+)\s*")
_NAME = r"[A-Za-z_][\w.]*"


def strip_comments_and_strings(text: str) -> str:
    """Remove comments, replace string literals by "" (keeps the structure for parsing)."""
    out, i, n = [], 0, len(text)
    while i < n:
        if text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif text[i] == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append('""')
            i = j + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _skip_parentheses(text: str, start: int) -> int:
    """Index after the parenthesis that closes the one at text[start]."""
    depth, i = 0, start
    while i < len(text):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def drop_annotations(text: str) -> str:
    result, i = [], 0
    for match in re.finditer(r"\bannotation\s*\(", text):
        if match.start() < i:
            continue
        result.append(text[i:match.start()])
        i = _skip_parentheses(text, match.end() - 1)
    result.append(text[i:])
    return "".join(result)


def split_statements(text: str):
    depth, current = 0, []
    for char in text:
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        if char == ";" and depth == 0:
            yield re.sub(r"\s+", " ", "".join(current)).strip()
            current = []
        else:
            current.append(char)


def top_level_modifier_names(modification: str) -> set:
    """Names modified in "(a=1, b(start=2), redeclare package M = X)" (top level only)."""
    inner = modification.strip()
    if not inner.startswith("("):
        return set()
    inner = inner[1:_skip_parentheses(inner, 0) - 1]
    names, depth, current = set(), 0, []
    for char in inner + ",":
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        if char == "," and depth == 0:
            part = "".join(current).strip()
            words = [w for w in re.split(r"[\s(=]", part) if w]
            while words and words[0] in _PREFIXES | {"package", "model", "record", "function", "block"}:
                words.pop(0)
            if words and "=" in part:
                names.add(words[0])
            current = []
        else:
            current.append(char)
    return names


@dataclass
class Component:
    name: str
    type: str
    prefixes: set
    has_default: bool
    public: bool

    @property
    def is_parameter(self):
        return bool(self.prefixes & {"parameter", "constant"})

    @property
    def is_connector(self):
        """Connectors by their usual names (the parser does not read the class of the type)."""
        last = self.type.rsplit(".", 1)[-1]
        return (".Interfaces." in self.type or bool(self.prefixes & {"input", "output"})
                or bool(re.search(r"(Input|Output|Port|Port_a|Port_b|Ports|Bus|Connector)$", last)))


@dataclass
class ClassInfo:
    name: str
    kind: str = ""
    partial: bool = False
    components: dict = field(default_factory=dict)
    extends: list = field(default_factory=list)   # (base name as written, modified names)


def parse_class(name: str, text: str) -> ClassInfo:
    """Declared components and extends of the (first) class of a file."""
    info = ClassInfo(name=name)
    code = drop_annotations(strip_comments_and_strings(text.lstrip("\ufeff")))
    public, in_declarations, first = True, True, True
    for statement in split_statements(code):
        if first and re.match(r"^within\b", statement):
            continue
        if first:
            first = False
            header = _HEADER.match(statement)
            if header:
                info.partial = "partial" in header.group(1)
                info.kind = header.group(2)
                statement = statement[header.end():]
                short = re.match(rf"^=\s*(?:\w+\s+)*?({_NAME})\s*(\(.*)?$", statement)
                if short:   # short class definition: record A = B(x=1)
                    info.extends.append((short.group(1), top_level_modifier_names(short.group(2) or "")))
                    return info
                statement = re.sub(r'^(""\s*)+', "", statement).strip()   # description string
        while True:
            section = _SECTION.match(statement)
            if not section:
                break
            keyword = section.group(1)
            if keyword in ("public", "protected"):
                public, in_declarations = keyword == "public", True
            else:
                in_declarations = False
            statement = statement[section.end():]
        if not in_declarations or not statement:
            continue
        extends = re.match(rf"^extends\s+({_NAME})\s*(\(.*)?", statement)
        if extends:
            if public:
                info.extends.append((extends.group(1), top_level_modifier_names(extends.group(2) or "")))
            continue
        words = statement.split(" ")
        prefixes = set()
        while words and words[0] in _PREFIXES:
            prefixes.add(words.pop(0))
        if not words or words[0] in _CLASS_KINDS or words[0] in _NOT_A_TYPE:
            continue
        match = re.match(rf"^({_NAME})(\s*\[[^\]]*\])?\s+([A-Za-z_]\w*)\s*(\[[^\]]*\])?\s*(.*)$", " ".join(words), re.S)
        if not match:
            continue
        rest = match.group(5)
        if rest and rest[0] not in "(=\"i":   # modification, binding, description or "if"
            continue
        after = rest[_skip_parentheses(rest, 0):] if rest.startswith("(") else rest
        has_default = after.lstrip().startswith(("=", ":="))
        info.components[match.group(3)] = Component(
            name=match.group(3), type=match.group(1), prefixes=prefixes,
            has_default=has_default, public=public)
    return info


# ---------------------------------------------------------------------------
# Library versions in git
# ---------------------------------------------------------------------------
def _git(*args) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


class LibraryVersion:
    """All .mo files of the library at one commit, parsed on demand."""

    def __init__(self, commit: str, library: str):
        self.commit, self.library = commit, library
        paths = _git("ls-tree", "-r", "--name-only", commit, "--", library).split("\n")
        self.paths = {p for p in paths if p.endswith(".mo")}
        self._texts = self._read_all(sorted(self.paths))
        self._parsed = {}

    def _read_all(self, paths: list) -> dict:
        if not paths:
            return {}
        process = subprocess.run(["git", "cat-file", "--batch"], input="\n".join(
            f"{self.commit}:{p}" for p in paths).encode() + b"\n", capture_output=True, check=True)
        data, texts, pos = process.stdout, {}, 0
        for path in paths:
            header_end = data.index(b"\n", pos)
            size = int(data[pos:header_end].split()[2])
            texts[path] = data[header_end + 1:header_end + 1 + size].decode("utf-8", errors="replace")
            pos = header_end + 1 + size + 1
        return texts

    @staticmethod
    def path_of(class_name: str):
        base = class_name.replace(".", "/")
        return [base + ".mo", base + "/package.mo"]

    @staticmethod
    def class_of(path: str) -> str:
        name = path[:-len("/package.mo")] if path.endswith("/package.mo") else path[:-3]
        return name.replace("/", ".")

    def exists(self, class_name: str) -> bool:
        return any(p in self.paths for p in self.path_of(class_name))

    def text(self, class_name: str):
        for path in self.path_of(class_name):
            if path in self._texts:
                return self._texts[path]
        return None

    def classes(self):
        return [self.class_of(p) for p in sorted(self.paths)]

    def parsed(self, class_name: str):
        if class_name not in self._parsed:
            text = self.text(class_name)
            self._parsed[class_name] = None if text is None else parse_class(class_name, text)
        return self._parsed[class_name]

    def resolve(self, name: str, scope: str) -> str:
        """Absolute name of a class referenced in scope (lookup in the enclosing packages)."""
        first = name.split(".")[0]
        parts = scope.split(".")
        for i in range(len(parts), 0, -1):
            prefix = ".".join(parts[:i])
            if self.exists(f"{prefix}.{first}"):
                return f"{prefix}.{name}"
        return name

    def bases(self, class_name: str):
        info = self.parsed(class_name)
        if not info:
            return []
        scope = class_name.rsplit(".", 1)[0]
        return [(self.resolve(base, scope), modified) for base, modified in info.extends]

    def interface(self, class_name: str, _seen=None) -> dict:
        """Public components of a class including those inherited within the library."""
        seen = _seen or set()
        if class_name in seen or self.parsed(class_name) is None:
            return {}
        seen.add(class_name)
        components = {}
        for base, modified in self.bases(class_name):
            for name, component in self.interface(base, seen).items():
                if name in modified and not component.has_default:
                    component = Component(component.name, component.type, component.prefixes, True, component.public)
                components[name] = component
        scope = class_name.rsplit(".", 1)[0]
        for name, component in self.parsed(class_name).components.items():
            components[name] = Component(component.name, self.resolve(component.type, scope),
                                         component.prefixes, component.has_default, component.public)
        return {n: c for n, c in components.items() if c.public}

    def subclasses(self, classes: set) -> set:
        """Classes of the library that extend one of classes, directly or indirectly."""
        children = {}
        for name in self.classes():
            for base, _ in self.bases(name):
                children.setdefault(base, set()).add(name)
        found, todo = set(), list(classes)
        while todo:
            for child in children.get(todo.pop(), ()):
                if child not in found:
                    found.add(child)
                    todo.append(child)
        return found

    def version(self):
        """version of the package annotation (not the versions in uses(...) or conversion(...))."""
        text = (self.text(self.library) or "").lstrip("\ufeff")
        for keyword in ("uses", "conversion"):
            while True:
                match = re.search(rf"\b{keyword}\s*\(", text)
                if not match:
                    break
                text = text[:match.start()] + text[_skip_parentheses(text, match.end() - 1):]
        match = re.search(r'\bversion\s*=\s*"([^"]+)"', text)
        return match.group(1) if match else None


# ---------------------------------------------------------------------------
# Changes
# ---------------------------------------------------------------------------
@dataclass
class Change:
    class_name: str
    kind: str          # moved_package, moved, removed_class, removed_parameter, removed_component,
    #                    changed_type, new_parameter_without_default
    detail: str
    lines: list        # lines for the draft (commands or comments)
    needs_decision: bool


def renamed_files(merge_base: str, head: str, library: str) -> dict:
    output = _git("diff", "--name-status", "-M50%", merge_base, head, "--", library)
    renames = {}
    for line in output.splitlines():
        parts = line.split("\t")
        if parts[0].startswith("R") and len(parts) == 3 and parts[1].endswith(".mo"):
            renames[parts[1]] = parts[2]
    return renames


def changed_files(merge_base: str, head: str, library: str) -> list:
    output = _git("diff", "--name-only", "--no-renames", merge_base, head, "--", library)
    return [p for p in output.splitlines() if p.endswith(".mo")]


def collapse_moved_packages(renames: dict, old: LibraryVersion) -> tuple:
    """Whole packages that moved with all their files: {old package: new package}, other renames."""
    packages = {}
    for old_path in sorted(renames):
        if not old_path.endswith("/package.mo"):
            continue
        old_dir, new_dir = old_path[:-len("/package.mo")], renames[old_path][:-len("/package.mo")]
        files = [p for p in old.paths if p.startswith(old_dir + "/")]
        if files and all(renames.get(p) == new_dir + p[len(old_dir):] for p in files):
            if not any(old_dir.startswith(d + "/") for d in packages):
                packages = {d: n for d, n in packages.items() if not d.startswith(old_dir + "/")}
                packages[old_dir] = new_dir
    rest = {o: n for o, n in renames.items() if not any(o.startswith(d + "/") for d in packages)}
    return ({old.class_of(d + "/package.mo"): old.class_of(n + "/package.mo") for d, n in packages.items()},
            {old.class_of(o): old.class_of(n) for o, n in rest.items()})


def _quote(names) -> str:
    return "{" + ", ".join(f'"{n}"' for n in names) + "}"


def compare_class(old_name: str, new_name: str, old: LibraryVersion, new: LibraryVersion) -> list:
    before, after = old.interface(old_name), new.interface(new_name)
    changes = []
    removed = sorted(set(before) - set(after))
    added = sorted(set(after) - set(before))
    removed_parameters = [n for n in removed if before[n].is_parameter]
    for name in removed_parameters:
        candidates = [a for a in added if after[a].is_parameter and after[a].type == before[name].type]
        guess = difflib.get_close_matches(name, candidates, n=1, cutoff=0.6) or [
            a for a in candidates if name.lower() in a.lower() or a.lower() in name.lower()][:1]
        lines = [f"convertModifiers(\"{old_name}\", {_quote([name])}, fill(\"\",0), true);"]
        if guess:
            lines = [f"// TODO {old_name}: parameter {name} removed. Renamed to {guess[0]}? Then use instead:",
                     f"//   convertElement(\"{old_name}\", \"{name}\", \"{guess[0]}\");"] + lines
        else:
            lines = [f"// TODO {old_name}: parameter {name} removed, its modifiers are dropped. Check the behaviour."] + lines
        changes.append(Change(old_name, "removed_parameter", name, lines, bool(guess)))
    for name in removed:
        if before[name].is_parameter or not before[name].is_connector:
            continue   # removed sub-models and variables are rarely used from outside
        changes.append(Change(old_name, "removed_component", f"{name} ({before[name].type})", [
            f"// TODO {old_name}: component {name} ({before[name].type}) removed. Connections and modifiers",
            f"//   of it in user models fail; convertElement(\"{old_name}\", \"{name}\", \"<new name>\") if renamed."], True))
    for name in sorted(set(before) & set(after)):
        if before[name].type != after[name].type and (before[name].is_parameter or before[name].is_connector):
            changes.append(Change(old_name, "changed_type", f"{name}: {before[name].type} -> {after[name].type}", [
                f"// TODO {old_name}: type of {name} changed from {before[name].type} to {after[name].type};",
                f"//   modifiers of {name} in user models may not fit any more."], True))
    for name in added:
        component = after[name]
        if component.is_parameter and not component.has_default and "final" not in component.prefixes:
            changes.append(Change(old_name, "new_parameter_without_default", name, [
                f"// TODO {old_name}: new parameter {name} has no default value. Better give it one in the model;",
                "//   otherwise set it in existing instances:",
                f"//   convertModifiers(\"{old_name}\", fill(\"\",0), {{\"{name}=<value>\"}});"], True))
    return changes


EXAMPLE_PACKAGES = re.compile(r"\.(Examples|Validation|Verification|Tutorial|Benchmarks)(\.|$)")


def is_example(name: str, version: LibraryVersion) -> bool:
    """Examples and validations are not used or extended in models of users."""
    if EXAMPLE_PACKAGES.search(name):
        return True
    return any(base.startswith("Modelica.Icons.Example") for base, _ in version.bases(name))


def find_changes(library: str, main_branch: str, head: str = "HEAD"):
    from ModelicaPyCI.utils import _get_commit_of_remote_branch
    merge_base = _git("merge-base", _get_commit_of_remote_branch(main_branch), head).strip()
    old, new = LibraryVersion(merge_base, library), LibraryVersion(head, library)
    renames = renamed_files(merge_base, head, library)
    moved_packages, moved_classes = collapse_moved_packages(renames, old)
    changes = []
    for old_name, new_name in sorted(moved_packages.items()):
        changes.append(Change(old_name, "moved_package", f"to {new_name}",
                              [f"convertClass(\"{old_name}\", \"{new_name}\");"], False))
    for old_name, new_name in sorted(moved_classes.items()):
        changes.append(Change(old_name, "moved", f"to {new_name}",
                              [f"convertClass(\"{old_name}\", \"{new_name}\");"], False))

    def moved_to(name):
        for old_package, new_package in moved_packages.items():
            if name == old_package or name.startswith(old_package + "."):
                return new_package + name[len(old_package):]
        return moved_classes.get(name, name)

    changed_classes = set()
    for path in changed_files(merge_base, head, library):
        name = old.class_of(path)
        if path.endswith("/package.mo"):
            continue
        if old.exists(name) and not new.exists(moved_to(name)):
            if is_example(name, old):
                continue
            same_name = [c for c in new.classes() if c.rsplit(".", 1)[-1] == name.rsplit(".", 1)[-1]]
            lines = [f"// TODO {name} was removed. Users that use or extend it need a replacement:",
                     f"//   keep it in {library}.Obsolete with annotation(obsolete=...) and",
                     f"//   convertClass(\"{name}\", \"{library}.Obsolete.{name.split('.', 1)[1]}\");"]
            lines += [f"//   or, if it moved: convertClass(\"{name}\", \"{c}\");" for c in same_name[:3]]
            changes.append(Change(name, "removed_class", "", lines, True))
        elif old.exists(name):
            changed_classes.add(name)
    # classes that inherit a changed class change as well (conversions are given per class)
    candidates = changed_classes | (old.subclasses(changed_classes) & set(old.classes()))
    for name in sorted(candidates):
        if new.exists(moved_to(name)) and not is_example(name, old):
            changes += compare_class(name, moved_to(name), old, new)
    return changes, old, new


# ---------------------------------------------------------------------------
# Conversion script of the version
# ---------------------------------------------------------------------------
def next_version(version: str) -> str:
    parts = (version or "0.0.0").split(".")
    while len(parts) < 3:
        parts.append("0")
    return f"{parts[0]}.{int(parts[1]) + 1 if parts[1].isdigit() else parts[1]}.0"


def find_script(library: str, new: LibraryVersion, old_version: str, new_version: str):
    """Name of the conversion script for this change, its text and whether it exists in the branch."""
    folder = f"{library}/Resources/Scripts/"
    scripts = sorted(Path(p).name for p in _git("ls-tree", "--name-only", new.commit, "--", folder).split("\n")
                     if p.endswith(".mos"))

    def read(name):
        return _git("show", f"{new.commit}:{folder}{name}")

    if new_version and new_version != old_version:
        name = f"Convert{library}_from_{old_version}_to_{new_version}.mos"
        return (name, read(name), True) if name in scripts else (name, None, False)
    # version not raised (yet): a script for the next version may exist already
    for name in scripts:
        if name.startswith(f"Convert{library}_from_{old_version}_to_"):
            return name, read(name), True
    return f"Convert{library}_from_{old_version}_to_{next_version(old_version)}.mos", None, False


def covered(change: Change, script_text: str) -> bool:
    """
    Whether the conversion script handles the change: a line with the class (in quotes) and, for
    changes of a component, its name. A comment such as
    // "AixLib.A.B" u: no conversion needed
    marks a change as handled that needs no conversion.
    """
    if not script_text:
        return False
    lines = [line for line in script_text.splitlines() if f'"{change.class_name}"' in line]
    if change.kind in ("moved_package", "moved", "removed_class"):
        return bool(lines)
    component = re.match(r"\w+", change.detail).group(0)
    return any(re.search(rf"\b{re.escape(component)}\b", line.replace(f'"{change.class_name}"', ""))
               for line in lines)


def conversion_entry(library: str, old_version: str, script_name: str) -> str:
    to_version = script_name.rsplit("_to_", 1)[1][:-len(".mos")]
    return (f'from(version="{old_version}", to="{to_version}",\n'
            f'  script="modelica://{library}/Resources/Scripts/{script_name}")')


def write_draft(path: Path, library: str, old_version: str, script_name: str, changes: list, base: str):
    lines = [f"// Draft of the conversion script {script_name}",
             f"// created by the CI (ModelicaPyCI.structure.conversion_check) from the changes compared to {base}.",
             "// Check every line, decide the TODOs and remove them, then save it as",
             f"// {library}/Resources/Scripts/{script_name} (or add the lines to it) and add",
             f"// {conversion_entry(library, old_version, script_name).replace(chr(10), ' ')}",
             f"// to the conversion annotation of {library}/package.mo.",
             "",
             "convertClear();", ""]
    for change in changes:
        lines += change.lines + [""]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines))


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
KIND_TEXT = {
    "moved_package": "package moved", "moved": "class moved", "removed_class": "class removed",
    "removed_parameter": "parameter removed", "removed_component": "component removed",
    "changed_type": "type of component changed", "new_parameter_without_default": "new parameter without default",
}


def summary(changes: list, uncovered: list, library: str, script_name: str, script_exists: bool,
            entry_missing: bool, old_version: str, draft_url: str, main_branch: str, draft_text: str) -> str:
    if not changes:
        return ""
    lines = [f"### Conversion script ({len(uncovered)} of {len(changes)} changes not covered)" if uncovered
             else f"### Conversion script ({len(changes)} changes, all covered)", ""]
    lines += [f"The public interface of {library} changed compared to `{main_branch}`: models of users "
              "may need to be converted."]
    if uncovered:
        target = f"`{library}/Resources/Scripts/{script_name}`"
        lines += ["", f"**Draft of the conversion script**: {draft_url or 'artifact conversion-check-result'}. "
                  f"Check it, decide the `TODO` lines and {'add the lines to' if script_exists else 'save it as'} "
                  f"{target}."]
    if entry_missing:
        lines += ["", f"Add to the conversion annotation of `{library}/package.mo`:", "", "```modelica",
                  conversion_entry(library, old_version, script_name), "```"]
    lines += ["", "| Class | Change | In the conversion script |", "|---|---|---|"]
    for change in changes[:MAX_TABLE_ROWS]:
        state = "✅" if change not in uncovered else ("⚠️ decide" if change.needs_decision else "draft")
        detail = f": {change.detail}" if change.detail else ""
        lines.append(f"| `{change.class_name}` | {KIND_TEXT[change.kind]}{detail} | {state} |")
    if len(changes) > MAX_TABLE_ROWS:
        lines.append(f"| … | {len(changes) - MAX_TABLE_ROWS} more, see the draft | |")
    if uncovered and len(draft_text) < 20000:
        lines += ["", "<details><summary>Draft</summary>", "", "```modelica", draft_text, "```", "", "</details>"]
    lines += ["", "<sub>Found with a simple parser (no Modelica tool): check the draft, and also changes it "
              "cannot see, e.g. a changed meaning of parameters. A change that needs no conversion is marked as "
              f"handled by a comment in the script with the class in quotes and the name, e.g. "
              f"<code>// \"{library}.A.B\" u: no conversion needed</code>.</sub>", ""]
    return "\n".join(lines)


def parse_args():
    parser = argparse.ArgumentParser(description="Changes of the public interface and draft of the conversion script")
    parser.add_argument("--library", required=True, help="Library to check, e.g. AixLib")
    parser.add_argument("--main-branch", default="main", help="Branch to compare with")
    parser.add_argument("--result-dir", default=None, help="Result folder (default: result folder of the CI config)")
    parser.add_argument("--page-url", default=None, help="URL of the published results of this branch")
    parser.add_argument("--head", default="HEAD", help="Commit to check (default: HEAD)")
    parser.add_argument("--fail-on-findings", action="store_true",
                        help="Exit with 1 if changes are not covered by the conversion script")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.result_dir:
        result_dir = Path(args.result_dir)
    else:
        from ModelicaPyCI.load_global_config import CI_CONFIG
        result_dir = Path(CI_CONFIG.get_dir_path("result"))
    output_dir = result_dir / RESULT_SUBDIR
    changes, old, new = find_changes(args.library, args.main_branch, args.head)
    old_version, new_version = old.version(), new.version()
    script_name, script_text, script_exists = find_script(args.library, new, old_version, new_version)
    uncovered = [c for c in changes if not covered(c, script_text)]
    package_text = new.text(args.library) or ""
    entry_missing = bool(changes) and not re.search(
        rf'from\s*\(\s*version\s*=\s*"{re.escape(old_version or "")}"', package_text)
    draft_name = script_name.replace(".mos", "_draft.mos")
    draft_text = ""
    if uncovered:
        write_draft(output_dir / draft_name, args.library, old_version, script_name, uncovered,
                    f"{args.main_branch} ({old_version})")
        draft_text = (output_dir / draft_name).read_text()
    draft_url = f"{args.page_url}/{RESULT_SUBDIR}/{draft_name}" if args.page_url and uncovered else None
    text = summary(changes, uncovered, args.library, script_name, script_exists, entry_missing,
                   old_version, draft_url, args.main_branch, draft_text)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / SUMMARY_FILE).write_text(text)
    (output_dir / "conversion_check.json").write_text(json.dumps({
        "old_version": old_version, "new_version": new_version, "script": script_name,
        "script_exists": script_exists, "package_entry_missing": entry_missing,
        "changes": [{"class": c.class_name, "kind": c.kind, "detail": c.detail, "covered": c not in uncovered}
                    for c in changes]}, indent=2))
    logger.info("%s changes of the public interface, %s not in the conversion script %s",
                len(changes), len(uncovered), script_name)
    for change in uncovered:
        logger.warning("%s: %s %s", change.class_name, KIND_TEXT[change.kind], change.detail)
    if args.fail_on_findings and (uncovered or entry_missing):
        exit(1)


if __name__ == "__main__":
    main()
