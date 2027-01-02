import { importRecordsItem } from "@base_import/import_records/import_records";
import { Component } from "@odoo/owl";
import { DropdownItem } from "@web/core/dropdown/dropdown_item";
import { registry } from "@web/core/registry";

/** "Past imports", under Odoo's own "Import" in the menu of a list. */
export class PastImports extends Component {
    static template = "advanced_import.PastImports";
    static components = { DropdownItem };

    async openPastImports() {
        // the menu closes on the press, so the services of the page, not those of this item
        const { action: actionService, orm } = this.env.services;
        const action = await orm.call("advanced.import", "action_past_imports", [
            this.env.searchModel.resModel,
        ]);
        actionService.doAction(action);
    }
}

registry
    .category("cogMenu")
    .add("past-imports-menu", { ...importRecordsItem, Component: PastImports }, { sequence: 2 });
