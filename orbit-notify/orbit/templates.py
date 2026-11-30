"""Template rendering: {{name}} placeholders, no loops or conditions."""
import re

MAX_TEMPLATE_BYTES = 16 * 1024
_VAR = re.compile(r"\{\{\s*(\w+)\s*\}\}")


class TemplateError(ValueError):
    code = "TPL-404"  # a variable the template uses was not supplied


def render(template: str, variables: dict) -> str:
    if len(template.encode()) > MAX_TEMPLATE_BYTES:
        raise ValueError("template larger than 16 KB")
    missing = [m for m in _VAR.findall(template) if m not in variables]
    if missing:  # never send a message with an unfilled placeholder
        raise TemplateError(f"missing variables: {', '.join(missing)}")
    return _VAR.sub(lambda m: str(variables[m.group(1)]), template)
