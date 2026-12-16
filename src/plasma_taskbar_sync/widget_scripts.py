"""Scripts for Plasma's live panel layout API (Plasma 6.8+)."""

SNAPSHOT = """
function snapshot() {
    var screens = [];
    for (var i = 0; i < screenCount; ++i) {
        var rect = screenGeometry(i);
        screens.push([rect.x, rect.y, rect.width, rect.height]);
    }
    return {
        version: applicationVersion,
        locked: locked,
        screens: screens,
        panels: panelSelection.map(function(id) {
            var panel = panelById(id);
            if (!panel) return null;
            var widgets = panel.widgets();
            // widgets() is in containment order, NOT panel order. Require the
            // saved layout to contain exactly the live widget IDs and indices.
            var byIndex = {};
            var complete = true;
            widgets.forEach(function(widget) {
                var index = widget.index;
                if (index < 0 || index >= widgets.length || index in byIndex ||
                    !widget.geometry || typeof widget.geometry.width !== "number") {
                    complete = false;
                }
                byIndex[index] = [widget.id, widget.type];
            });
            panel.currentConfigGroup = ["General"];
            var order = panel.readConfig("AppletOrder", "");
            var ordered = Object.keys(byIndex).map(function(index) { return byIndex[index]; });
            complete = complete && order === ordered.map(function(pair) { return pair[0]; }).join(";");
            var screen = panel.screen;
            var rect = screens[screen];
            return {
                id: panel.id, type: panel.type, edge: panel.location, locked: panel.locked,
                screen: screen, active: !!rect && rect[2] > 0 && rect[3] > 0,
                applets: complete ? ordered : null
            };
        })
    };
}
"""

EDIT = """
(function() {
    function fail(message) { print(JSON.stringify({error: message})); }
    function equal(a, b) { return JSON.stringify(a) === JSON.stringify(b); }
    function selected(plugin) { return allowed.indexOf(plugin) !== -1; }
    var before = snapshot();
    if (!equal(before, expected)) {
        fail("panel layout or screen assignments changed before the write");
        return;
    }
    // Validate every planned operation before making any change.
    for (var id in operations) {
        var panel = before.panels.find(function(panel) { return panel && panel.id === Number(id); });
        if (!panel || !panel.active || panel.locked || before.locked || !panel.applets) {
            fail("panel is not ready to edit");
            return;
        }
        var items = operations[id];
        var liveIds = panel.applets.map(function(pair) { return pair[0]; });
        var protectedIds = panel.applets.filter(function(pair) { return !selected(pair[1]); })
                                        .map(function(pair) { return pair[0]; });
        if (phase === "add") {
            if (!items.every(function(plugin) {
                return selected(plugin) && knownWidgetTypes.indexOf(plugin) !== -1 &&
                    !panel.applets.some(function(pair) { return pair[1] === plugin; });
            })) {
                fail("widget already present, outside the selection, or not installed");
                return;
            }
        } else if (phase === "reorder") {
            if (items.length !== liveIds.length || new Set(items).size !== items.length ||
                !items.every(function(id) { return liveIds.indexOf(id) !== -1; }) ||
                !equal(items.filter(function(id) { return protectedIds.indexOf(id) !== -1; }), protectedIds)) {
                fail("requested reorder does not preserve the unselected widgets");
                return;
            }
        } else if (phase !== "remove" || !items.every(function(id) {
            return liveIds.indexOf(id) !== -1 && protectedIds.indexOf(id) === -1;
        })) {
            fail("requested removal is outside the selection");
            return;
        }
    }
    var added = {};
    for (var id in operations) {
        var panel = panelById(Number(id));
        var items = operations[id];
        if (phase === "add") {
            added[id] = [];
            for (var i = 0; i < items.length; ++i) {
                var widget = panel.addWidget(items[i]);
                if (!widget || widget.type !== items[i] || !widget.id) {
                    fail("could not add " + items[i] + " to panel " + id);
                    return;
                }
                added[id].push(widget.id);
            }
        } else if (phase === "reorder") {
            // Pull an applet forward to each position. This also avoids the
            // Plasma 6.8 index setter's clamp on moving an applet to the end.
            // A protected applet can cross selected applets, but never another
            // protected applet, and is never recreated or reconfigured.
            for (var i = 0; i < items.length; ++i) {
                var widget = panel.widgetById(items[i]);
                if (widget.index !== i) {
                    widget.index = i;
                    if (widget.index !== i) {
                        fail("Plasma did not move widget " + items[i]);
                        return;
                    }
                }
            }
        } else {
            for (var i = 0; i < items.length; ++i) panel.widgetById(items[i]).remove();
        }
    }
    print(JSON.stringify({added: added}));
})();
"""
