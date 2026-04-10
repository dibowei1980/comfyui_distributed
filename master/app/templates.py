import os

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "..", "web", "webapp")


def load_template(name: str) -> str:
    path = os.path.join(TEMPLATES_DIR, name)
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def render_template(name: str, **kwargs) -> str:
    html = load_template(name)
    for key, value in kwargs.items():
        placeholder = f"__{key}__"
        html = html.replace(placeholder, str(value) if value else "")
    return html
