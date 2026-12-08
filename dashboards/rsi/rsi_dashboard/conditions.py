"""RSI research access varies independently of the shared Baseline prompt."""
DEFAULT_CONDITION = "sees-last-forecast"
HISTORICAL_PAIRED = ("full-web", "fri-blocked")
DOMAINS = {
    "sees-last-forecast": [],
    "full-web": [],
    "fri-blocked": ["forecastingresearch.org"],
}
LABELS = {
    "sees-last-forecast": "Sees last forecast",
    "full-web": "Full web access",
    "fri-blocked": "FRI domain excluded",
    "legacy": "Earlier run (access unrecorded)",
}
