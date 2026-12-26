"""Lightweight neuro-symbolic sanity checks for paper equations.

Balanced-LaTeX checks always run (stdlib only). Optional SymPy parsing and
Pint dimensional homogeneity checks are attempted when the libraries are
installed; missing libraries or unparseable LaTeX degrade to informational
fields and never raise.
"""

from __future__ import annotations

import ast
import operator
import re
from typing import Any

_GREEK = {
    "alpha": "alpha",
    "beta": "beta",
    "gamma": "gamma",
    "delta": "delta",
    "epsilon": "epsilon",
    "varepsilon": "epsilon",
    "zeta": "zeta",
    "eta": "eta",
    "theta": "theta",
    "vartheta": "theta",
    "iota": "iota",
    "kappa": "kappa",
    "lambda": "lam",
    "mu": "mu",
    "nu": "nu",
    "xi": "xi",
    "pi": "pi",
    "rho": "rho",
    "sigma": "sigma",
    "tau": "tau",
    "upsilon": "upsilon",
    "phi": "phi",
    "varphi": "phi",
    "chi": "chi",
    "psi": "psi",
    "omega": "omega",
    "Gamma": "Gamma",
    "Delta": "Delta",
    "Theta": "Theta",
    "Lambda": "Lambda",
    "Xi": "Xi",
    "Pi": "Pi",
    "Sigma": "Sigma",
    "Phi": "Phi",
    "Psi": "Psi",
    "Omega": "Omega",
    "infty": "oo",
}
_FRAC_RE = re.compile(r"\\frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}")
_SQRT_RE = re.compile(r"\\sqrt\s*\{([^{}]*)\}")
_TEXT_CMD_RE = re.compile(r"\\(?:mathrm|mathbf|mathit|text|operatorname|mathcal|mathbb)\s*\{([^{}]*)\}")


def check_latex_balance(latex: str) -> tuple[bool, list[str]]:
    """Check braces, math delimiters, \\left/\\right and environments."""
    raw = str(latex or "")
    issues: list[str] = []
    if not raw.strip():
        return False, ["empty equation"]

    brace_depth = 0
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            brace_depth += 1
        elif char == "}":
            brace_depth -= 1
            if brace_depth < 0:
                issues.append("unmatched closing brace")
                brace_depth = 0
        index += 1
    if brace_depth > 0:
        issues.append("unclosed opening brace")

    left_count = len(re.findall(r"\\left(?![A-Za-z])", raw))
    right_count = len(re.findall(r"\\right(?![A-Za-z])", raw))
    if left_count != right_count:
        issues.append("unbalanced \\left/\\right")

    env_stack: list[str] = []
    for match in re.finditer(r"\\(begin|end)\s*\{([^{}]+)\}", raw):
        kind, name = match.group(1), match.group(2).strip()
        if kind == "begin":
            env_stack.append(name)
        else:
            if not env_stack:
                issues.append(f"unexpected \\end{{{name}}}")
            elif env_stack[-1] != name:
                issues.append(f"mismatched environment \\end{{{name}}}")
                env_stack.pop()
            else:
                env_stack.pop()
    if env_stack:
        issues.append(f"unclosed environment {env_stack[-1]}")

    dollar_count = len(re.findall(r"(?<!\\)\$", raw))
    if dollar_count % 2:
        issues.append("unbalanced $ delimiters")
    return (len(issues) == 0), issues


def _latex_to_plain(latex: str) -> str:
    text = str(latex or "").strip()
    text = text.replace("$", " ")
    text = re.sub(r"\\(?:left|right|big|Big|bigg|Bigg)\b", "", text)
    text = re.sub(r"\\[,;:!]", " ", text)
    text = re.sub(r"\\(?:quad|qquad)\b", " ", text)
    # Unwrap repeated \frac{...}{...}.
    for _ in range(12):
        new = _FRAC_RE.sub(r"((\1)/(\2))", text)
        if new == text:
            break
        text = new
    for _ in range(6):
        new = _SQRT_RE.sub(r"sqrt(\1)", text)
        if new == text:
            break
        text = new
    text = _TEXT_CMD_RE.sub(r"\1", text)
    text = text.replace("\\cdot", "*").replace("\\times", "*")
    text = text.replace("\\div", "/")
    text = text.replace("\\,", " ")
    text = re.sub(r"_\{([A-Za-z0-9]+)\}", r"_\1", text)
    text = text.replace("{", "(").replace("}", ")")
    text = text.replace("^", "**")

    def repl_cmd(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in _GREEK:
            return _GREEK[name]
        # Unknown command: drop the backslash so parsing may still succeed.
        return " " + name + " "

    text = re.sub(r"\\([A-Za-z]+)", repl_cmd, text)
    return re.sub(r"\s+", " ", text).strip()


def _sympy_check(latex: str) -> dict[str, Any]:
    try:
        import sympy  # type: ignore
        from sympy.parsing.sympy_parser import (  # type: ignore
            convert_xor,
            implicit_multiplication_application,
            parse_expr,
            standard_transformations,
        )
    except Exception:
        return {
            "available": False,
            "parsed": None,
            "error": "sympy unavailable",
        }
    raw = str(latex or "").strip()
    if not raw:
        return {"available": True, "parsed": False, "error": "empty equation"}
    if len(raw) > 500:
        return {"available": True, "parsed": None, "error": "equation too long to parse"}
    if re.search(r"\\begin\{(?:matrix|pmatrix|bmatrix|cases|aligned|array|eqnarray)", raw):
        return {
            "available": True,
            "parsed": None,
            "error": "environment not parsed by sanity checker",
        }
    plain = _latex_to_plain(raw)
    sides = [part.strip() for part in plain.split("=")]
    if len(sides) > 2:
        # Chained equality a = b = c: parse each side individually.
        expressions = sides
    else:
        expressions = sides
    transformations = standard_transformations + (
        implicit_multiplication_application,
        convert_xor,
    )
    parsed_any = False
    errors: list[str] = []
    for expr in expressions:
        if not expr or not re.search(r"[A-Za-z0-9]", expr):
            continue
        if len(expr) > 300:
            errors.append("expression too long")
            continue
        try:
            parse_expr(
                expr,
                transformations=transformations,
                evaluate=False,
            )
            parsed_any = True
        except Exception as exc:  # noqa: BLE001 - parse failure is informational
            message = f"{type(exc).__name__}: {exc}".strip()
            errors.append(message[:120])
    if not expressions or not any(expr for expr in expressions):
        return {"available": True, "parsed": None, "error": "no expression"}
    if parsed_any and not errors:
        return {
            "available": True,
            "parsed": True,
            "error": "",
            "sympy_version": getattr(sympy, "__version__", ""),
        }
    return {
        "available": True,
        "parsed": False if not parsed_any else None,
        "error": "; ".join(errors)[:240],
    }


_SAFE_BINOPS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
}
_SAFE_UNARYOPS: dict[type[ast.unaryop], Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _safe_eval_expr(expr: str, names: dict[str, Any]) -> Any:
    """Safely evaluate an arithmetic expression via ``ast`` (no ``eval``)."""
    tree = ast.parse(expr, mode="eval")

    def visit(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError("unsupported constant")
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in names:
                raise ValueError(f"unknown identifier: {node.id}")
            return names[node.id]
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARYOPS:
            return _SAFE_UNARYOPS[type(node.op)](visit(node.operand))
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BINOPS:
            left = visit(node.left)
            right = visit(node.right)
            if isinstance(node.op, ast.Pow):
                if isinstance(right, (int, float)) and abs(right) > 100:
                    raise ValueError("exponent out of bounds")
            return _SAFE_BINOPS[type(node.op)](left, right)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "sqrt"
            and len(node.args) == 1
            and not node.keywords
        ):
            return visit(node.args[0]) ** 0.5
        raise ValueError(f"unsupported AST node: {type(node).__name__}")

    return visit(tree)


def verify_dimensional_homogeneity(
    raw_latex: str, symbol_units: dict[str, str] | None = None
) -> dict[str, Any]:
    """Check ``lhs = rhs`` dimensional consistency when units are supplied.

    ``symbol_units`` maps symbol names to Pint unit strings (for example
    ``{"v": "meter / second", "t": "second"}``). Without annotations this is a
    no-op returning ``checked: False``.
    """
    if not symbol_units or not isinstance(symbol_units, dict):
        return {
            "checked": False,
            "homogeneous": None,
            "reason": "no_unit_annotations",
        }
    try:
        import pint  # type: ignore
    except Exception:
        return {
            "checked": False,
            "homogeneous": None,
            "reason": "pint_unavailable",
        }
    raw = str(raw_latex or "").strip()
    if not raw or "=" not in raw:
        return {
            "checked": False,
            "homogeneous": None,
            "reason": "not_an_assignment",
        }
    plain = _latex_to_plain(raw)
    if plain.count("=") != 1:
        return {
            "checked": False,
            "homogeneous": None,
            "reason": "multiple_equals",
        }
    lhs, rhs = (part.strip() for part in plain.split("=", 1))
    lhs_token = re.sub(r"[^A-Za-z0-9_]+", "", lhs)
    if not lhs_token or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", lhs_token):
        return {
            "checked": False,
            "homogeneous": None,
            "reason": "unsupported_lhs",
        }
    unit_map = {str(k): str(v) for k, v in symbol_units.items() if str(k).strip()}
    if lhs_token not in unit_map:
        return {
            "checked": False,
            "homogeneous": None,
            "reason": "missing_lhs_unit",
        }
    if not re.fullmatch(r"[A-Za-z0-9_+\-*/(). ]+", rhs):
        return {
            "checked": False,
            "homogeneous": None,
            "reason": "unsupported_rhs_syntax",
        }
    identifiers = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", rhs))
    known = {"sqrt", "pi"}
    missing = sorted(
        ident
        for ident in identifiers
        if ident not in unit_map and ident not in known
    )
    if missing:
        return {
            "checked": False,
            "homogeneous": None,
            "reason": f"unknown_symbols:{','.join(missing[:6])}",
        }
    try:
        ureg = pint.UnitRegistry()
        names: dict[str, Any] = {"sqrt": lambda x: x**0.5}
        try:
            names["pi"] = 3.141592653589793
        except Exception:
            pass
        for symbol, unit_text in unit_map.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", symbol):
                continue
            try:
                names[symbol] = ureg.Quantity(1.0, unit_text)
            except Exception:
                return {
                    "checked": False,
                    "homogeneous": None,
                    "reason": f"invalid_unit:{symbol}",
                }
        rhs_expr = rhs.replace("^", "**")
        rhs_value = _safe_eval_expr(rhs_expr, names)
        lhs_qty = ureg.Quantity(1.0, unit_map[lhs_token])
        if hasattr(rhs_value, "dimensionality"):
            homogeneous = lhs_qty.dimensionality == rhs_value.dimensionality
            return {
                "checked": True,
                "homogeneous": bool(homogeneous),
                "lhs_unit": str(lhs_qty.units),
                "rhs_dimensionality": str(rhs_value.dimensionality),
                "reason": "" if homogeneous else "dimensionality_mismatch",
            }
        return {
            "checked": True,
            "homogeneous": False,
            "lhs_unit": str(lhs_qty.units),
            "rhs_dimensionality": "dimensionless",
            "reason": "rhs_is_dimensionless",
        }
    except Exception as exc:  # noqa: BLE001 - pint errors never crash ingestion
        return {
            "checked": False,
            "homogeneous": None,
            "reason": f"pint_error:{type(exc).__name__}",
        }


def verify_ir_equations(ir: dict[str, Any]) -> dict[str, Any]:
    """Verify each equation in ``ir`` in place and return a report."""
    if not isinstance(ir, dict):
        return {
            "ok": True,
            "checked": 0,
            "equations": {},
            "issues": [],
            "counts": {"total": 0, "balanced": 0, "unbalanced": 0},
        }
    equations = ir.get("equations") if isinstance(ir.get("equations"), list) else []
    ir_symbol_units: dict[str, str] = {}
    conflicting_symbols: set[str] = set()
    for sym in ir.get("symbols") if isinstance(ir.get("symbols"), list) else []:
        if not isinstance(sym, dict):
            continue
        raw_sym = str(sym.get("symbol") or "").strip()
        unit = str(sym.get("unit") or "").strip()
        if not raw_sym or not unit:
            continue
        norm_sym = re.sub(r"_\{([A-Za-z0-9]+)\}", r"_\1", raw_sym).replace(" ", "")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", norm_sym):
            continue
        if norm_sym in ir_symbol_units and ir_symbol_units[norm_sym] != unit:
            conflicting_symbols.add(norm_sym)
            ir_symbol_units.pop(norm_sym, None)
        elif norm_sym not in conflicting_symbols:
            ir_symbol_units[norm_sym] = unit
    report_equations: dict[str, Any] = {}
    all_issues: list[dict[str, Any]] = []
    balanced_count = 0
    sympy_parsed_count = 0
    dimensional_checked = 0
    dimensional_mismatches = 0

    for index, eq in enumerate(equations):
        if not isinstance(eq, dict):
            continue
        eq_id = str(eq.get("id") or f"eq_{index + 1}")
        raw_latex = str(eq.get("raw_latex") or eq.get("latex") or "")
        balanced, issues = check_latex_balance(raw_latex)
        if balanced:
            balanced_count += 1
        sympy_result = _sympy_check(raw_latex)
        if sympy_result.get("parsed") is True:
            sympy_parsed_count += 1
        eq_units = eq.get("symbol_units") if isinstance(eq.get("symbol_units"), dict) else None
        if eq_units:
            symbol_units = {**ir_symbol_units, **eq_units}
        elif ir_symbol_units:
            symbol_units = ir_symbol_units
        else:
            symbol_units = None
        dimensional = verify_dimensional_homogeneity(raw_latex, symbol_units)
        if dimensional.get("checked"):
            dimensional_checked += 1
            if dimensional.get("homogeneous") is False:
                dimensional_mismatches += 1
        verification = {
            "balanced": balanced,
            "issues": issues,
            "sympy_available": bool(sympy_result.get("available")),
            "sympy_parsed": sympy_result.get("parsed"),
            "sympy_error": str(sympy_result.get("error") or ""),
            "dimensional": dimensional,
            "ok": bool(
                balanced
                and dimensional.get("homogeneous") is not False
            ),
        }
        eq["verification"] = verification
        report_equations[eq_id] = verification
        if issues:
            all_issues.append({"eq_id": eq_id, "issues": issues})
        if dimensional.get("homogeneous") is False:
            all_issues.append(
                {
                    "eq_id": eq_id,
                    "issues": [
                        f"dimensional mismatch: {dimensional.get('reason') or ''}"
                    ],
                }
            )

    unbalanced = len(report_equations) - balanced_count
    return {
        "ok": unbalanced == 0 and dimensional_mismatches == 0,
        "checked": len(report_equations),
        "equations": report_equations,
        "issues": all_issues,
        "counts": {
            "total": len(report_equations),
            "balanced": balanced_count,
            "unbalanced": unbalanced,
            "sympy_parsed": sympy_parsed_count,
            "dimensional_checked": dimensional_checked,
            "dimensional_mismatches": dimensional_mismatches,
        },
    }


__all__ = [
    "check_latex_balance",
    "verify_dimensional_homogeneity",
    "verify_ir_equations",
]
