"""Single source of branding truth. Non-Python surfaces (pyproject, README,
install.sh, LICENSE) are pinned to these strings by tests/test_branding.py —
drift breaks the suite."""
PRODUCT_NAME = "Mailpi"
STEWARD = "Tripcuro"
BRAND_FULL = f"{PRODUCT_NAME} by {STEWARD}"          # "Mailpi by Tripcuro"
TAGLINE = "Self-hosted mail workstation"
STEWARD_URL = "https://tripcuro.com"
REPO_URL = "https://github.com/tripcuro/mailpi"
THEME_COLOR = "#0f1115"        # must equal --bg in static/app.css (test-pinned)
BACKGROUND_COLOR = "#0f1115"
