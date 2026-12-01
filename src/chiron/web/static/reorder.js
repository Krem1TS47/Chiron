// Drag and drop to reorder the roster and candidate tables. The order lives in the
// page URL (the roster and candidates params), so a drop rewrites that list and
// reloads; the arrow links do the same without JavaScript.
(function () {
    var SCROLL_KEY = "chiron-scroll";

    try {
        var y = sessionStorage.getItem(SCROLL_KEY);
        if (y !== null) {
            sessionStorage.removeItem(SCROLL_KEY);
            window.scrollTo(0, Number(y));
        }
    } catch (e) { /* storage unavailable: keep the default scroll */ }

    document.querySelectorAll("table[data-list]").forEach(function (table) {
        var body = table.tBodies[0];
        var dragged = null;
        if (!body) return;

        body.addEventListener("dragstart", function (event) {
            dragged = event.target.closest("tr");
            if (!dragged) return;
            dragged.classList.add("dragging");
            event.dataTransfer.effectAllowed = "move";
            event.dataTransfer.setData("text/plain", dragged.dataset.id);
        });

        body.addEventListener("dragover", function (event) {
            if (!dragged) return;
            event.preventDefault();
            var row = event.target.closest("tr");
            if (!row || row === dragged || row.parentNode !== body) return;
            var box = row.getBoundingClientRect();
            var after = event.clientY > box.top + box.height / 2;
            body.insertBefore(dragged, after ? row.nextSibling : row);
        });

        body.addEventListener("drop", function (event) {
            event.preventDefault();
        });

        body.addEventListener("dragend", function () {
            if (!dragged) return;
            dragged.classList.remove("dragging");
            dragged = null;
            var ids = Array.prototype.map.call(body.rows, function (r) { return r.dataset.id; });
            var url = new URL(window.location.href);
            var list = table.dataset.list;
            if (url.searchParams.get(list) === ids.join(",")) return;
            url.searchParams.set(list, ids.join(","));
            url.searchParams.delete("error");
            url.searchParams.delete("notice");
            try { sessionStorage.setItem(SCROLL_KEY, String(window.scrollY)); } catch (e) { /* ignore */ }
            window.location.assign(url.toString());
        });
    });
})();
