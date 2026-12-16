import os

# Must be set before any test imports a Qt module so UI tests run headless.
os.environ["QT_QPA_PLATFORM"] = "offscreen"
