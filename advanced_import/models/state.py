"""What one call of the import has to remember while Odoo's own code runs."""

CONTEXT_KEY = 'advanced_import_state'


def get_state(env):
    """ The state of the running import, or None outside of one.

    The web client can send any context, so only the real object counts.
    """
    state = env.context.get(CONTEXT_KEY)
    return state if isinstance(state, ImportState) else None


class ValuesWithBlanks(dict):
    """ Values for one record that also know which cells were empty. """
    blanks = frozenset()


class ImportState:

    def __init__(self, dryrun=False, settings=None):
        self.dryrun = dryrun
        # False when other code calls the import: then only the history is kept
        self.screen = settings is not None
        settings = settings or {}
        self.match_field = settings.get('match_field') or False
        self.match_action = settings.get('match_action') or 'create'
        self.exclude = {int(row) for row in settings.get('exclude') or []}
        self.history = None

        # the file, read once for all rounds of this call
        self.file_cache = {}
        self.reader = None
        self.raw_rows = []      # rows that aren't blank, with the header
        self.file_length = 0
        self.kept = []          # which rows with data aren't left out
        self.cells = []         # the cells of those rows, for each of `data`
        self.res_model = None
        self.sheet_rows = []    # the row number in the sheet, for each of `data`
        self.groups = {}        # {index in data: all indexes of the same record}
        self.left_out = {}      # like `references`, for rows that are left out
        self.references = {}    # {'id' or None: {value: index in data}}

        self.total = 0
        self.window_end = None
        self.notices = []

        self.floors = {}
        self.made = set()       # values made on the way, already in the history
        self.lookups = {}
        self.suggestions = {}

        self.created = self.updated = self.unchanged = self.skipped = 0
        self.cleared = {}
        self.begin(0)

    def begin(self, start):
        """ Get ready for a round that starts at this row of the data. """
        self.start = start
        self.index_map = []     # row given to Odoo -> row of the data
        self.cell_problems = []
        self.failed = set()
        self.created = self.updated = self.unchanged = self.skipped = 0

    def cell_problem(self, index, field, value, message, hint=''):
        self.cell_problems.append({
            'index': index, 'field': field, 'value': value, 'message': message, 'hint': hint,
        })

    def floor(self, model):
        """ The highest id of the model before this import touched it. What is above it was
        made by this transaction, because nobody else's new records are visible in it. """
        if model._name not in self.floors:
            model.env.cr.execute('SELECT COALESCE(MAX(id), 0) FROM "%s"' % model._table)
            self.floors[model._name] = model.env.cr.fetchone()[0]
        return self.floors[model._name]
