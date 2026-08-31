"""Small Python-only static observations, not an execution or correctness gate."""

from __future__ import annotations

import ast
import hashlib

from agentproof.domain.source_bundle import SourceFile, SourceFinding, SourceSnapshot


_RULE_VERSION = "source-python.v1"
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_ABSTRACT_NAMES = {"abstractmethod", "abstractproperty", "abstractclassmethod", "abstractstaticmethod"}
_INTERFACE_NAMES = {"ABC", "ABCMeta", "Protocol"}


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name(node.value)}.{node.attr}"
    if isinstance(node, ast.Subscript):
        return _name(node.value)
    if isinstance(node, ast.Call):
        return _name(node.func)
    return ""


def _interface_symbols(tree: ast.Module) -> tuple[set[str], set[str]]:
    abstract = set(_ABSTRACT_NAMES)
    interfaces = set(_INTERFACE_NAMES)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in {"abc", "typing", "typing_extensions"}:
            for alias in node.names:
                if alias.name in _ABSTRACT_NAMES:
                    abstract.add(alias.asname or alias.name)
                if alias.name in _INTERFACE_NAMES:
                    interfaces.add(alias.asname or alias.name)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {"abc", "typing", "typing_extensions"}:
                    root = alias.asname or alias.name
                    abstract.update(f"{root}.{item}" for item in _ABSTRACT_NAMES)
                    interfaces.update(f"{root}.{item}" for item in _INTERFACE_NAMES)
    abstract.update(f"abc.{item}" for item in _ABSTRACT_NAMES)
    interfaces.update({"abc.ABC", "abc.ABCMeta", "typing.Protocol", "typing_extensions.Protocol"})
    return abstract, interfaces


def _body_nodes(body: list[ast.stmt]):
    """Visit one function body without attributing nested definitions to it."""

    pending: list[ast.AST] = list(reversed(body))
    while pending:
        node = pending.pop()
        if isinstance(node, (*_FUNCTIONS, ast.Lambda, ast.ClassDef)):
            continue
        yield node
        pending.extend(reversed(list(ast.iter_child_nodes(node))))


def _builtin_is_shadowed(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if node.id == "NotImplementedError":
                return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.arg)):
            if getattr(node, "name", getattr(node, "arg", "")) == "NotImplementedError":
                return True
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if any((alias.asname or alias.name) == "NotImplementedError" for alias in node.names):
                return True
    return False


def _finding(
    snapshot: SourceSnapshot, file: SourceFile, *, rule: str, line: int,
    end_line: int | None = None, severity: str = "medium", summary: str, recommendation: str,
) -> SourceFinding | None:
    end = end_line or line
    evidence = [chunk.evidence_id for chunk in snapshot.chunks
                if chunk.path == file.path and chunk.start_line <= end and chunk.end_line >= line]
    if not evidence:
        return None
    identity = f"{_RULE_VERSION}\0{file.path}\0{file.sha256}\0{rule}\0{line}\0{end}"
    return SourceFinding(
        finding_id="RULE-" + hashlib.sha256(identity.encode("utf-8")).hexdigest(),
        origin="rule", category="STATIC_RISK", severity=severity, summary=summary,
        recommendation=recommendation, evidence_ids=evidence[:64],
        rule_id=f"{_RULE_VERSION}:{rule}", verification="static_observation",
    )


class _Visitor(ast.NodeVisitor):
    def __init__(self, tree: ast.Module, snapshot: SourceSnapshot, file: SourceFile) -> None:
        self.snapshot, self.file = snapshot, file
        self.abstract, self.interfaces = _interface_symbols(tree)
        self.interface_depth = 0
        self.shadowed_error = _builtin_is_shadowed(tree)
        self.findings: list[SourceFinding] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        is_interface = any(_name(base) in self.interfaces for base in node.bases) or any(
            keyword.arg == "metaclass" and _name(keyword.value) in self.interfaces
            for keyword in node.keywords
        )
        self.interface_depth += int(is_interface)
        self.generic_visit(node)
        self.interface_depth -= int(is_interface)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        # Stub declarations and abstract interfaces are not unfinished business
        # implementations. Concrete no-op hooks remain observations, not defects.
        abstract = self.interface_depth or any(
            _name(decorator) in self.abstract for decorator in node.decorator_list
        )
        if not abstract:
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    body = body[1:]
            if body and all(isinstance(item, ast.Pass) or (
                isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant)
                and item.value.value is Ellipsis
            ) for item in body):
                finding = _finding(
                    self.snapshot, self.file, rule="EMPTY_FUNCTION_BODY", line=node.lineno,
                    end_line=getattr(node, "end_lineno", node.lineno), severity="low",
                    summary="函数体仅包含 pass / 省略号占位（可有文档字符串）。这是静态观察，不代表业务功能一定未实现。",
                    recommendation="核对该函数是否为预期的空钩子；若承担业务能力，请补充实现和可复现测试。",
                )
                if finding:
                    self.findings.append(finding)
            if not self.shadowed_error:
                for item in _body_nodes(body):
                    if not isinstance(item, ast.Raise) or item.exc is None:
                        continue
                    if _name(item.exc) != "NotImplementedError":
                        continue
                    finding = _finding(
                        self.snapshot, self.file, rule="NOT_IMPLEMENTED_PATH", line=item.lineno,
                        end_line=getattr(item, "end_lineno", item.lineno),
                        summary="函数包含显式抛出 NotImplementedError 的代码路径；未执行该路径，也未确认它在实际业务中可达。",
                        recommendation="核对该分支是预期接口边界还是待实现能力，并在自己的受控环境补充路径测试。",
                    )
                    if finding:
                        self.findings.append(finding)
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef


def inspect_source_snapshot(snapshot: SourceSnapshot) -> list[SourceFinding]:
    """Parse Python as data, returning only evidence-linked observations.

    No import of the uploaded modules, bytecode generation, dependency install,
    subprocess, or test execution is performed. Other languages are AI-readable
    but intentionally have no language-specific static rules in this version.
    """

    findings: list[SourceFinding] = []
    for file in snapshot.files:
        if file.language != "python":
            continue
        try:
            tree = ast.parse(file.content.removeprefix("\ufeff"), mode="exec")
        except SyntaxError as error:
            line = min(max(error.lineno or 1, 1), max(file.line_count, 1))
            finding = _finding(
                snapshot, file, rule="SYNTAX_PARSE_ERROR", line=line,
                summary="当前 Python 解析器无法解析该文件。可能存在语法错误或语言版本不兼容，未运行代码。",
                recommendation="核对项目声明的 Python 版本，并在自己的受控环境用匹配版本执行语法检查和测试。",
            )
            if finding:
                findings.append(finding)
            continue
        except (RecursionError, ValueError):
            finding = _finding(
                snapshot, file, rule="PARSER_LIMIT", line=1, severity="low",
                summary="该 Python 文件超出当前静态解析器能力，本文件的语义检查不完整。",
                recommendation="人工复核该文件，并在自己的受控环境使用适合项目版本的分析工具。",
            )
            if finding:
                findings.append(finding)
            continue
        try:
            visitor = _Visitor(tree, snapshot, file)
            visitor.visit(tree)
            findings.extend(visitor.findings)
        except RecursionError:
            finding = _finding(
                snapshot, file, rule="PARSER_LIMIT", line=1, severity="low",
                summary="该 Python 文件超出当前静态遍历深度，本文件的语义检查不完整。",
                recommendation="人工复核该文件，并在自己的受控环境使用适合项目版本的分析工具。",
            )
            if finding:
                findings.append(finding)
    return findings
