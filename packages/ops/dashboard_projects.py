"""Project-specific inputs to the production release and forecast job."""
from dataclasses import dataclass


@dataclass(frozen=True)
class ForecastInstrument:
    forecast: tuple            # argv after the release Python; {results} and {site} are paths
    post_run: tuple = ()       # optional argv after the release Python; {results}, {run_id} and {site} are paths


@dataclass(frozen=True)
class Dashboard:
    project: str
    web: str                   # relative to project, contains the frontend manifest
    build: tuple               # argv after the release Python; {results} and {site} are paths
    forecast: tuple            # argv after the release Python
    downloads: tuple = ()
    required: tuple = ()
    assets: tuple = ()         # (source relative to project, destination relative to site)
    block: str = ''            # survey payload used to validate publications
    assembled: str = ''        # optional preassembled frontend relative to project
    refresh: tuple = ()        # optional data-only command after the release Python
    rebuilt: str = ''          # regex of state/results files that the build makes again; not copied to the bucket
    questions: str = ''        # regex of the question and scenario files in project data/; copied to the bucket
    extras: tuple = ()         # optional pip extras to install in production (e.g. ('composed',))
    instruments: tuple = ()    # optional additional forecast instruments: ((name, ForecastInstrument), ...)

    def forecast_instrument(self, name=None):
        if name is None:
            return ForecastInstrument(self.forecast)
        for inst_name, spec in self.instruments:
            if inst_name == name:
                return spec
        raise ValueError(f'Unknown forecast instrument {name!r} for {self.project}')


AIRO_FILES = ('forecasts.csv', 'rationales.csv', 'debriefs.csv', 'redlines-data.zip')
# The AIRO build makes these files again from the raw run logs and state/data.
AIRO_REBUILT = (r'^((graph[12]|databank|timeline|conditional|capability|axes|method|rationales)_data\.json'
                r'|(forecasts|rationales|debriefs)\.csv|redlines-data\.zip|validation/latest-integrity\.json)$')
# The question sets of each instrument version and the scenario (condition) files.
AIRO_QUESTIONS = r'instruments/|autoarc_\w+\.json$|\w+_conditions\.json$'
DASHBOARDS = {
    # AIRO has its own accrual, eligibility and publication scripts.
    'airo': Dashboard('dashboards/airo', 'web/demo', (), (), AIRO_FILES,
                      ('forecasts.csv', 'rationales.csv', 'redlines-data.zip'),
                      (('web/img', 'web/img'), ('web/fonts', 'web/fonts')), assembled='index.html',
                      rebuilt=AIRO_REBUILT, questions=AIRO_QUESTIONS),
    'eeai': Dashboard('dashboards/eeai', 'eeai/web',
                      ('-m', 'eeai', 'build', '--publication', '--runs', '{results}', '--site', '{site}'),
                      ('-m', 'eeai', 'run', '--out', '{results}'),
                      ('eeai-data.zip',), ('eeai-data.zip',),
                      (('eeai/web/img', 'web/img'), ('eeai/web/fonts', 'web/fonts')), block='EEAI',
                      refresh=('-m', 'eeai', 'refresh'),
                      extras=('composed',),
                      instruments=(
                          ('composed', ForecastInstrument(
                              forecast=('-m', 'eeai', 'run', '--instrument', 'composed', '--out', '{results}'),
                              post_run=('-m', 'eeai', 'simulate', '{run_id}', '--runs', '{results}'),
                          )),
                      )),
    'rsi': Dashboard('dashboards/rsi', 'rsi_dashboard/web',
                     ('-m', 'rsi_dashboard', '--publication', '--results', '{results}', '--site', '{site}'),
                     ('-m', 'rsi_dashboard.run', '--condition', 'sees-last-forecast', '--out', '{results}'), block='SURVEY'),
}
