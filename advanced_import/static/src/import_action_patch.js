import { ImportAction } from "@base_import/import_action/import_action";
import { ImportDataProgress } from "@base_import/import_data_progress/import_data_progress";
import { _t } from "@web/core/l10n/translation";
import { downloadFile } from "@web/core/network/download";
import { patch } from "@web/core/utils/patch";

const XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
const SHOWN = 100;

/** What the screen remembers of one file. */
function emptyState() {
    return {
        status: "", // "", ready, problems, warnings, stopped, paused
        problems: [],
        complete: true,
        notices: [],
        counts: { created: 0, updated: 0, unchanged: 0, skipped: 0 },
        total: 0,
        // records of this file that are saved already, and where the rest starts
        saved: 0,
        savedRow: 0,
        historyId: false,
        ids: [],
        // rows that stay out: their numbers, and [number, problem] for the file to fix
        exclude: [],
        leftOut: [],
        showAll: false,
    };
}

patch(ImportAction.prototype, {
    setup() {
        super.setup();
        this.state.advanced = emptyState();
        this.state.advancedMatch = { field: "", action: "create", fields: [] };
    },

    async advancedLoadMatchFields() {
        if (this.resModel && !this.state.advancedMatch.fields.length) {
            this.state.advancedMatch.fields = await this.model.orm.call(
                "base_import.import",
                "advanced_match_fields",
                [this.resModel]
            );
        }
    },

    //--------------------------------------------------------------------------
    // What the template shows
    //--------------------------------------------------------------------------

    get advanced() {
        return this.state.advanced;
    },

    get advancedErrors() {
        return this.advanced.problems.filter((problem) => problem.level === "error");
    },

    get advancedShownProblems() {
        return this.advanced.showAll
            ? this.advanced.problems
            : this.advanced.problems.slice(0, SHOWN);
    },

    /** Rows of the records with an error, whole records only. */
    get advancedBadRows() {
        return [...new Set(this.advancedErrors.flatMap((problem) => problem.rows))].sort(
            (one, other) => one - other
        );
    },

    get advancedBadRecords() {
        return new Set(this.advancedErrors.filter((p) => p.rows.length).map((p) => p.rows[0])).size;
    },

    get advancedCanLeaveOut() {
        const rows = this.advancedBadRows.length;
        return (
            rows > 0 &&
            (rows < this.advanced.total || this.advanced.saved > 0) &&
            this.advancedErrors.every((problem) => problem.rows.length)
        );
    },

    get advancedTitle() {
        const { status, saved, savedRow } = this.advanced;
        const records = this.advancedBadRecords;
        const rows = this.advancedBadRows.length;
        const bad = !records
            ? _t("The file has a problem.")
            : rows === 1
            ? _t("1 record has a problem.")
            : records === 1
            ? _t("1 record has a problem (%(rows)s rows).", { rows })
            : _t("%(records)s records have a problem (%(rows)s rows).", { records, rows });
        if (status === "stopped") {
            return saved
                ? _t("%(saved)s records are saved, up to row %(row)s.", { saved, row: savedRow }) +
                      " " +
                      bad
                : bad + " " + _t("Nothing is imported.");
        }
        return saved ? bad : bad + " " + _t("Nothing is imported yet.");
    },

    get advancedReadyText() {
        const { created, updated, unchanged, skipped } = this.advanced.counts;
        const parts = [_t("%s new", created)];
        if (updated) {
            parts.push(_t("%s to update", updated));
        }
        if (unchanged) {
            parts.push(_t("%s already the same", unchanged));
        }
        if (skipped) {
            parts.push(_t("%s skipped, already in Odoo", skipped));
        }
        return _t("No problems found: %s.", parts.join(", "));
    },

    get advancedMatchChoices() {
        const names = new Set(this.state.advancedMatch.fields);
        return this.model.columns
            .filter((column) => column.fieldInfo && names.has(column.fieldInfo.fieldPath))
            .map((column) => ({
                name: column.fieldInfo.fieldPath,
                label: column.fieldInfo.string,
            }));
    },

    get advancedHasOptions() {
        return (
            this.advancedHasId ||
            this.advancedMatchChoices.length > 0 ||
            this.advancedDateFormats.length > 0
        );
    },

    get advancedHasId() {
        return this.model.columns.some((column) =>
            ["id", ".id"].includes(column.fieldInfo?.fieldPath)
        );
    },

    /** Odoo shows the date format for CSV files only, but Excel files can hold text dates too. */
    get advancedDateFormats() {
        const option = this.model.formattingOptionsValues.date_format;
        const isCsv = (this.state.filename || "").toLowerCase().endsWith(".csv");
        const hasDate = this.model.columns.some((column) =>
            ["date", "datetime"].includes(column.fieldInfo?.type)
        );
        if (isCsv || !hasDate || !option.value) {
            return [];
        }
        return option.options.includes(option.value)
            ? option.options
            : [option.value, ...option.options];
    },

    advancedPlace(problem) {
        if (!problem.from) {
            return "";
        }
        return problem.from === problem.to ? `${problem.from}` : `${problem.from}-${problem.to}`;
    },

    //--------------------------------------------------------------------------
    // Changes that call for a new check
    //--------------------------------------------------------------------------

    advancedReset() {
        const { saved, savedRow, historyId, ids, exclude, leftOut } = this.advanced;
        this.state.advanced = {
            ...emptyState(),
            saved,
            savedRow,
            historyId,
            ids,
            exclude,
            leftOut,
        };
        this.state.isTested = false;
    },

    advancedStartOver() {
        this.state.advanced = emptyState();
        this.state.isPaused = false;
        this.state.isTested = false;
        this.model.importOptionsValues.skip.value = 0;
    },

    async onOptionChanged() {
        await super.onOptionChanged(...arguments);
        this.advancedReset();
        this.advancedCheckMatch();
    },

    onFieldChanged() {
        super.onFieldChanged(...arguments);
        this.advancedReset();
        this.advancedCheckMatch();
    },

    onFieldLanguageChanged() {
        super.onFieldLanguageChanged(...arguments);
        this.advancedReset();
    },

    async handleFilesUpload(files) {
        if (files?.length) {
            // a new file is a new import, also when part of the last one is saved
            this.advancedStartOver();
        }
        await super.handleFilesUpload(...arguments);
        await this.advancedLoadMatchFields();
        this.advancedCheckMatch();
    },

    onAdvancedMatchAction(ev) {
        this.state.advancedMatch.action = ev.target.value;
        this.advancedReset();
        this.advancedCheckMatch();
    },

    onAdvancedMatchField(ev) {
        this.state.advancedMatch.field = ev.target.value;
        this.advancedReset();
    },

    advancedCheckMatch() {
        const match = this.state.advancedMatch;
        const choices = this.advancedMatchChoices;
        if (!choices.some((choice) => choice.name === match.field)) {
            match.field = choices.length ? choices[0].name : "";
        }
        if (!match.field || this.advancedHasId) {
            match.action = "create";
        }
    },

    //--------------------------------------------------------------------------
    // Check and import
    //--------------------------------------------------------------------------

    async handleImport(isTest = true) {
        if (isTest) {
            await this.advancedCheck();
            return;
        }
        if (!["ready", "warnings", "paused"].includes(this.advanced.status)) {
            if ((await this.advancedCheck()) !== "ready") {
                return;
            }
        }
        await this.advancedImport();
    },

    async advancedCall(dryrun, skip) {
        const model = this.model;
        const columns = model.columns;
        const fields = columns.map((column) =>
            model.getFinalFieldName
                ? model.getFinalFieldName(column)
                : Boolean(column.fieldInfo) && column.fieldInfo.fieldPath
        );
        const match = this.state.advancedMatch;
        const options = {
            ...model.formattedImportOptions,
            skip,
            advanced_import: {
                match_field: match.field,
                match_action: match.action,
                exclude: this.advanced.exclude,
            },
        };
        try {
            return await model.orm.silent.call(
                "base_import.import",
                "execute_import",
                [model.id, fields, columns.map((column) => column.name.trim().toLowerCase()), options],
                {
                    dryrun,
                    context: { ...model.context, tracking_disable: options.tracking_disable },
                }
            );
        } catch (error) {
            const text = error.data?.message || error.data?.arguments?.[0] || error.message;
            return { error: text || _t("The connection to the server was lost.") };
        }
    },

    advancedProgress(message, skip) {
        const progress = this.state.importProgress;
        progress.step = 1;
        progress.value = 0;
        this.model.handleInterruption = false;
        let component;
        if (this.isBatched) {
            component = {
                class: ImportDataProgress,
                props: {
                    stopImport: () => this.stopImport(),
                    totalSteps: this.totalSteps,
                    importProgress: progress,
                },
            };
        }
        this.model.block(message, component);
        return (next, total) => {
            progress.step += 1;
            progress.value = Math.round((100 * (next - skip)) / Math.max(total - skip, 1));
        };
    },

    get advancedSkip() {
        return parseInt(this.model.importOptionsValues.skip.value) || 0;
    },

    advancedFail(text) {
        this.advanced.problems.push({
            from: 0,
            to: 0,
            rows: [],
            field: false,
            letter: "",
            column: "",
            value: "",
            message: text,
            hint: "",
            level: "error",
            phase: "file",
        });
    },

    /** Look at every row and save nothing. */
    async advancedCheck() {
        this.advancedReset();
        this.model.importMessages = [];
        this.model._updateComments();
        const advanced = this.advanced;
        const start = this.advancedSkip;
        const advance = this.advancedProgress(_t("Checking the file"), start);
        let skip = start;
        let interrupted = false;
        try {
            while (true) {
                const result = await this.advancedCall(true, skip);
                if (result.error) {
                    this.advancedFail(result.error);
                    break;
                }
                const found = result.advanced;
                advanced.problems.push(...found.problems);
                advanced.notices.push(...found.notices);
                advanced.complete = advanced.complete && found.complete;
                advanced.total = found.total;
                for (const name in advanced.counts) {
                    advanced.counts[name] += found[name];
                }
                if (!found.next) {
                    break;
                }
                skip = found.next;
                advance(found.next, found.total);
                if (this.model.handleInterruption) {
                    interrupted = true;
                    break;
                }
            }
        } finally {
            this.model.unblock();
        }
        advanced.notices = [...new Set(advanced.notices)];
        this.advancedMarkColumns();
        if (this.advancedErrors.length) {
            advanced.status = "problems";
        } else if (interrupted) {
            advanced.status = "";
        } else {
            advanced.status = advanced.problems.length ? "warnings" : "ready";
        }
        this.state.isTested = advanced.status === "ready";
        return advanced.status;
    },

    /** Save batch after batch. Stops at a batch with a problem and keeps what is saved. */
    async advancedImport() {
        const advanced = this.advanced;
        advanced.problems = [];
        let skip = this.advancedSkip;
        const advance = this.advancedProgress(_t("Importing"), skip);
        let status = "done";
        try {
            while (true) {
                const result = await this.advancedCall(false, skip);
                if (result.error) {
                    this.advancedFail(result.error);
                    status = "stopped";
                    break;
                }
                const found = result.advanced;
                if (found.history_id) {
                    advanced.historyId = found.history_id;
                    advanced.saved = found.total_created + found.total_updated;
                }
                if (found.failed) {
                    advanced.problems = found.problems;
                    advanced.total = found.total;
                    status = "stopped";
                    break;
                }
                advanced.savedRow = found.last_row;
                advanced.ids.push(...result.ids);
                await this.advancedPushFiles(result);
                if (!found.next) {
                    break;
                }
                skip = found.next;
                this.model.importOptionsValues.skip.value = skip;
                advance(found.next, found.total);
                if (this.model.handleInterruption) {
                    status = "paused";
                    break;
                }
            }
        } finally {
            this.model.unblock();
        }
        this.state.isPaused = status !== "done" && advanced.saved > 0;
        if (status !== "done") {
            this.advancedMarkColumns();
            advanced.status = status;
            return;
        }
        await this.advancedFinish();
    },

    /** Pictures and files go to the server after the rows, in calls of their own. */
    async advancedPushFiles(result) {
        if (!result.binary_filenames) {
            return;
        }
        const model = this.model;
        const context = model.context;
        model.context = { ...context, advanced_import_history_id: this.advanced.historyId };
        try {
            await model._pushLocalImageToRecords(result.ids, result.binary_filenames, false);
        } finally {
            model.context = context;
        }
    },

    async advancedFinish() {
        const { historyId, ids, leftOut, saved } = this.advanced;
        if (leftOut.length) {
            await this.advancedDownload(leftOut);
            if (historyId) {
                await this.model.orm.call("base_import.import", "advanced_keep_problem_rows", [
                    this.model.id,
                    this.model.formattedImportOptions,
                    leftOut,
                ]);
            }
        }
        const text = [
            saved === 1 ? _t("1 record imported.") : _t("%s records imported.", saved),
        ];
        if (leftOut.length) {
            text.push(
                leftOut.length === 1
                    ? _t("1 row was left out.")
                    : _t("%s rows were left out.", leftOut.length),
                _t("Fix that in the file you just got, and import that file.")
            );
        }
        const buttons = [];
        let close = () => {};
        if (historyId) {
            buttons.push({
                name: _t("Undo"),
                onClick: async () => {
                    close();
                    await this.advancedUndo(historyId);
                },
            });
        }
        close = this.notification.add(text.join(" "), {
            type: leftOut.length ? "warning" : "success",
            sticky: true,
            buttons,
        });
        this.advancedStartOver();
        if (ids.length) {
            (this.openRecords || this.exit).call(this, [...new Set(ids)]);
        }
    },

    async advancedUndo(historyId) {
        // not the services of this screen: the button also works after it is closed
        const { orm, action } = this.env.services;
        await action.doAction(await orm.call("advanced.import", "action_undo", [[historyId]]), {
            onClose: async () => {
                const [history] = await orm.read("advanced.import", [historyId], ["state"]);
                if (history.state !== "done" && this.advanced.historyId === historyId) {
                    // nothing of the file is saved any more, so don't go on halfway
                    this.advancedStartOver();
                }
            },
        });
    },

    //--------------------------------------------------------------------------
    // Rows with a problem
    //--------------------------------------------------------------------------

    /** [row, problem] for each row of the records with an error. A record stays whole: its
     * own row and all its lines, with the problem beside the row that has it. */
    advancedProblemRows() {
        const texts = new Map(this.advancedBadRows.map((row) => [row, []]));
        for (const problem of this.advancedErrors) {
            if (problem.from) {
                const place = problem.column || problem.letter;
                const text = [problem.message, problem.hint].filter(Boolean).join(" ");
                texts.get(problem.from)?.push(place ? `${place}: ${text}` : text);
            }
        }
        return [...texts].map(([row, lines]) => [row, lines.join(" ")]);
    },

    async advancedDownload(rows) {
        const content = await this.model.orm.call("base_import.import", "advanced_problem_rows", [
            this.model.id,
            this.model.formattedImportOptions,
            rows,
        ]);
        const bytes = Uint8Array.from(atob(content), (char) => char.charCodeAt(0));
        const name = (this.state.filename || "file").replace(/\.[^.]+$/, "");
        downloadFile(new Blob([bytes], { type: XLSX }), `${name} - ${_t("bad rows")}.xlsx`, XLSX);
    },

    onAdvancedDownload() {
        return this.advancedDownload(
            [...this.advanced.leftOut, ...this.advancedProblemRows()].sort((a, b) => a[0] - b[0])
        );
    },

    /** Go on without the records that have a problem. */
    async onAdvancedLeaveOut() {
        const rows = this.advancedProblemRows();
        this.advanced.leftOut = [...this.advanced.leftOut, ...rows].sort((a, b) => a[0] - b[0]);
        this.advanced.exclude = [...this.advanced.exclude, ...rows.map(([row]) => row)];
        this.advanced.status = "";
        const status = await this.advancedCheck();
        if (status === "ready" || status === "warnings") {
            await this.advancedImport();
        }
    },

    onAdvancedImportAnyway() {
        return this.advancedImport();
    },

    /** Mark the columns with a value that Odoo doesn't know, with Odoo's own choices for it. */
    advancedMarkColumns() {
        for (const column of this.model.columns) {
            const field = column.fieldInfo;
            if (!field) {
                continue;
            }
            const errors = new Map();
            for (const problem of this.advancedErrors) {
                const isChoice = ["many2one", "many2many", "selection", "boolean"].includes(
                    field.type
                );
                if (problem.field !== field.fieldPath || problem.phase !== "value" || !isChoice) {
                    continue;
                }
                const key = problem.value || problem.message;
                if (errors.has(key)) {
                    errors.get(key).rows.to = problem.to;
                } else {
                    errors.set(key, {
                        type: "danger",
                        message: problem.message,
                        value: problem.value,
                        rows: { from: problem.from - 1, to: problem.to - 1 },
                        moreinfo: problem.moreinfo || undefined,
                    });
                }
            }
            column.errors = [...errors.values()];
            column.resultNames = [];
        }
    },
});
