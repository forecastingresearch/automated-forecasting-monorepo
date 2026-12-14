"""The composed instrument: the panel forecasts the parts, and the page computes the whole from them.

The parts (*components*) are, for example, one industry's output or one
occupation's unemployment rate. Each is forecast as five quantiles. A
simulation then draws values of every component and applies accounting
identities, which gives forecasts of outcomes such as GDP growth.

    components.json      the definition: scenarios, industries, occupations, components (spec.py expands it)
    data/baselines.csv   the 2025 values offered to the models (make_baselines.py; not tracked)
    workspace.py         what each model is given, and how its files are read
    validate.py          the check a model runs on its own files
    run.py               asks the panel (python3 -m eeai run --instrument composed)
    simulate.py          a run's answers -> simulation.json (python3 -m eeai simulate RUN_ID; needs numpy)
    forecasts.py         what the page draws
    export.py            what the download holds

The design is FRI's note "Initial economy model for the dashboard" (13 and 18
November 2026). The README's section on the composed instrument says what is
asked and what is still open.
"""
