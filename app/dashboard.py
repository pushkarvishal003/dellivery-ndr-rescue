from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse

from .config import TMS_API_KEY
from .tms import TMSClient
from .store import db, event
from .security import mask_pii


router = APIRouter()


# --------------------------------------------------
# LIVE NDR FROM TMS
# --------------------------------------------------


@router.get("/api/ops/live-ndr")
async def live_ndr():
    if not TMS_API_KEY:
        raise HTTPException(
            status_code=503,
            detail="TMS API key is not configured"
        )

    t = TMSClient(TMS_API_KEY)

    try:
        # Dashboard loads only the first page for faster response.
        # Full pagination remains available in TMSClient.get_ndr().
        data = await t.request(
            "GET",
            "/v1/ndr",
            params={
                "status": "open",
                "page": 1,
                "per_page": 50
            }
        )

        rows = data.get("items", data.get("ndr", data.get("data", [])))

        if not isinstance(rows, list):
            rows = []

        for item in rows:
            customer = item.get("customer") or {}
            item["language"] = (
                item.get("language")
                or customer.get("preferred_language")
                or "-"
            )

        return {"total": len(rows), "ndr": rows}

    except HTTPException:
        raise
    except Exception as e:
        print("Live NDR error; sensitive details suppressed")
        raise HTTPException(
            status_code=502,
            detail="Unable to fetch live NDR from TMS"
        )
    finally:
        await t.close()


# --------------------------------------------------
# DASHBOARD PAGE
# --------------------------------------------------

@router.get("/ops", response_class=HTMLResponse)
async def ops_dashboard():
    return DASHBOARD_HTML


# --------------------------------------------------
# CONVERSATIONS API
# --------------------------------------------------

@router.get("/api/ops/conversations")
async def ops_conversations(
    status: str = Query(default="all"),
    q: str = Query(default="")
):
    c = db()

    try:
        sql = """
            SELECT
                cv.id,
                cv.awb,
                cv.status,
                cv.language,
                cv.outcome,
                cv.created_at,
                (
                    SELECT COUNT(*)
                    FROM messages m
                    WHERE m.conversation_id = cv.id
                ) AS message_count
            FROM conversations cv
            WHERE 1=1
        """

        params = []

        if status != "all":
            sql += " AND cv.status=?"
            params.append(status)

        if q.strip():
            sql += " AND cv.awb LIKE ?"
            params.append("%" + q.strip() + "%")

        sql += " ORDER BY cv.created_at DESC LIMIT 500"

        rows = c.execute(sql, params).fetchall()

        return {
            "conversations": [dict(row) for row in rows]
        }

    finally:
        c.close()


# --------------------------------------------------
# TMS SHIPMENT TIMELINE API
# --------------------------------------------------

@router.get("/api/ops/conversations/{conversation_id}/timeline")
async def ops_shipment_timeline(conversation_id: str):
    c = db()
    try:
        row = c.execute(
            "SELECT awb FROM conversations WHERE id=?",
            (conversation_id,)
        ).fetchone()
    finally:
        c.close()

    if not row:
        raise HTTPException(404, "Conversation not found")

    if not TMS_API_KEY:
        raise HTTPException(503, "TMS API key is not configured")

    t = TMSClient(TMS_API_KEY)
    try:
        shipment = await t.shipment(row["awb"])
        source = shipment.get("timeline") or []

        safe_timeline = []
        for item in source:
            event_name = str(item.get("event", "UNKNOWN"))
            detail = str(item.get("detail", ""))

            if event_name.upper() == "ADDRESS_UPDATED":
                detail = "[ADDRESS_MASKED]"
            else:
                detail = mask_pii(detail)

            safe_timeline.append({
                "at": item.get("at"),
                "event": event_name,
                "detail": detail
            })

        return {"awb": row["awb"], "timeline": safe_timeline}

    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "Unable to fetch shipment timeline from TMS")
    finally:
        await t.close()


# --------------------------------------------------
# METRICS API
# --------------------------------------------------

@router.get("/api/ops/metrics")
async def ops_metrics():
    c = db()

    try:
        total = c.execute(
            "SELECT COUNT(*) FROM conversations"
        ).fetchone()[0]

        open_count = c.execute(
            "SELECT COUNT(*) FROM conversations WHERE status='open'"
        ).fetchone()[0]

        human_count = c.execute(
            "SELECT COUNT(*) FROM conversations WHERE status='needs_human'"
        ).fetchone()[0]

        rescued = c.execute(
            """
            SELECT COUNT(*)
            FROM conversations
            WHERE outcome IN (
                'reattempt_scheduled',
                'address_updated',
                'prepaid_updated'
            )
            """
        ).fetchone()[0]

        rto = c.execute(
            """
            SELECT COUNT(*)
            FROM conversations
            WHERE outcome='rto_confirmed'
            """
        ).fetchone()[0]

        return {
            "total": total,
            "open": open_count,
            "needs_human": human_count,
            "rescued": rescued,
            "rto_confirmed": rto
        }

    finally:
        c.close()


# --------------------------------------------------
# HUMAN TAKEOVER API
# --------------------------------------------------

@router.post("/api/ops/conversations/{conversation_id}/takeover")
async def human_takeover(conversation_id: str):
    c = db()

    try:
        row = c.execute(
            "SELECT awb FROM conversations WHERE id=?",
            (conversation_id,)
        ).fetchone()

        if not row:
            raise HTTPException(
                status_code=404,
                detail="Conversation not found"
            )

        awb = row["awb"]

        c.execute(
            """
            UPDATE conversations
            SET status='needs_human'
            WHERE id=?
            """,
            (conversation_id,)
        )

        c.commit()

    finally:
        c.close()

    event(
        awb,
        "HUMAN_TAKEOVER",
        "Conversation assigned for human review"
    )

    return {
        "success": True,
        "conversation_id": conversation_id,
        "status": "needs_human"
    }


# --------------------------------------------------
# DASHBOARD HTML
# --------------------------------------------------

DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="en">

<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">

<title>Dellivery NDR Rescue - Operations</title>

<style>

* {
    box-sizing: border-box;
}

body {
    font-family: Arial, sans-serif;
    margin: 0;
    background: #f3f5f9;
    color: #202938;
}

header {
    background: #172554;
    color: white;
    padding: 22px;
}

header h1 {
    margin: 0;
}

main {
    padding: 22px;
}

.cards {
    display: grid;
    grid-template-columns: repeat(
        auto-fit,
        minmax(145px, 1fr)
    );
    gap: 14px;
}

.card {
    background: white;
    padding: 18px;
    border-radius: 10px;
    box-shadow: 0 2px 8px #0001;
}

.number {
    font-size: 27px;
    font-weight: bold;
    margin-top: 8px;
}

.controls {
    display: flex;
    gap: 10px;
    margin: 22px 0;
    flex-wrap: wrap;
}

input, select, button {
    padding: 11px;
    border: 1px solid #ccd2df;
    border-radius: 6px;
}

button {
    background: #1d4ed8;
    color: white;
    cursor: pointer;
    border: 0;
}

button:hover {
    background: #1e40af;
}

.panel {
    margin-top: 22px;
    background: white;
    padding: 18px;
    border-radius: 10px;
    box-shadow: 0 2px 8px #0001;
}

.table-wrap {
    overflow-x: auto;
}

table {
    width: 100%;
    border-collapse: collapse;
    background: white;
    min-width: 650px;
}

th, td {
    padding: 12px;
    border-bottom: 1px solid #e5e7eb;
    text-align: left;
    vertical-align: top;
}

th {
    background: #e8edf7;
}

#history {
    white-space: pre-wrap;
    line-height: 1.6;
}

.error {
    color: #b91c1c;
    padding: 10px;
}

.muted {
    color: #64748b;
    font-size: 13px;
}

.live-count {
    font-weight: bold;
    color: #1d4ed8;
    margin-bottom: 12px;
}

</style>
</head>

<body>

<header>
    <h1>Dellivery NDR Rescue</h1>
    <p>Operations Control Dashboard</p>
</header>

<main>

    <div class="cards">

        <div class="card">
            Total Conversations
            <div class="number" id="total">0</div>
        </div>

        <div class="card">
            Open
            <div class="number" id="open">0</div>
        </div>

        <div class="card">
            Needs Human
            <div class="number" id="human">0</div>
        </div>

        <div class="card">
            Rescued
            <div class="number" id="rescued">0</div>
        </div>

        <div class="card">
            RTO Confirmed
            <div class="number" id="rto">0</div>
        </div>

    </div>


    <!-- LIVE NDR SECTION -->

    <div class="panel">

        <h2>Live NDR Shipments</h2>

        <p class="muted">
            Live open NDR records fetched from TMS.
        </p>

        <div class="controls">

            <input
                id="liveSearch"
                placeholder="Search AWB, Brand or Reason"
            >

            <button id="liveRefreshBtn">
                Refresh Live NDR
            </button>

        </div>

        <div class="live-count" id="liveCount">
            Loading live NDR...
        </div>

        <div class="table-wrap">

            <table>

                <thead>
                    <tr>
                        <th>NDR ID</th>
                        <th>AWB</th>
                        <th>Brand</th>
                        <th>Failure Reason</th>
                        <th>Courier Remark</th>
                        <th>Language</th>
                    </tr>
                </thead>

                <tbody id="liveRows">

                    <tr>
                        <td colspan="6">Loading live NDR...</td>
                    </tr>

                </tbody>

            </table>

        </div>

    </div>


    <!-- CONVERSATION FILTERS -->

    <div class="controls">

        <input
            id="search"
            placeholder="Search AWB"
        >

        <select id="status">

            <option value="all">All Status</option>
            <option value="open">Open</option>
            <option value="needs_human">Needs Human</option>
            <option value="closed">Closed</option>

        </select>

        <button id="refreshBtn">
            Refresh Conversations
        </button>

    </div>


    <!-- CONVERSATIONS -->

    <div class="panel">

        <h2>NDR Conversations</h2>

        <div class="table-wrap">

            <table>

                <thead>
                    <tr>
                        <th>AWB</th>
                        <th>Record</th>
                        <th>Status</th>
                        <th>Language</th>
                        <th>Outcome</th>
                        <th>Messages</th>
                        <th>Created</th>
                        <th>Action</th>
                    </tr>
                </thead>

                <tbody id="rows">

                    <tr>
                        <td colspan="8">Loading...</td>
                    </tr>

                </tbody>

            </table>

        </div>

    </div>


    <!-- CONVERSATION HISTORY -->

    <div class="panel" id="detail" hidden>

        <h2>Conversation History</h2>

        <div id="history"></div>
        <h3>TMS Shipment Timeline</h3>
        <div id="shipmentTimeline">Select a conversation to load timeline.</div>

    </div>

</main>


<script>

const el = (id) => document.getElementById(id);


function safe(value) {

    return String(value ?? "").replace(
        /[&<>"']/g,
        ch => ({
            "&": "&amp;",
            "<": "&lt;",
            ">": "&gt;",
            '"': "&quot;",
            "'": "&#39;"
        })[ch]
    );

}


async function getJSON(url, options = {}) {

    const response = await fetch(url, options);

    const data = await response.json();

    if (!response.ok) {
        throw new Error(
            data.detail || "Request failed: " + response.status
        );
    }

    return data;

}


// --------------------------------------------------
// LOAD METRICS
// --------------------------------------------------

async function loadMetrics() {

    const d = await getJSON("/api/ops/metrics");

    el("total").textContent = d.total;
    el("open").textContent = d.open;
    el("human").textContent = d.needs_human;
    el("rescued").textContent = d.rescued;
    el("rto").textContent = d.rto_confirmed;

}


// --------------------------------------------------
// LOAD LIVE NDR
// --------------------------------------------------

let liveNdrData = [];


function getField(item, names) {

    for (const name of names) {

        if (
            item[name] !== undefined &&
            item[name] !== null &&
            item[name] !== ""
        ) {
            return item[name];
        }

    }

    return "-";

}


function renderLiveNdr() {

    const tbody = el("liveRows");
    const search = el("liveSearch").value
        .trim()
        .toLowerCase();

    const filtered = liveNdrData.filter(item => {

        const searchable = [
            getField(item, ["ndr_id", "id"]),
            getField(item, ["awb", "awb_number"]),
            getField(item, ["brand", "brand_name"]),
            getField(item, ["reason_code", "reason"]),
            getField(item, ["courier_remark", "courier_remarks", "remark"]),
            getField(item, ["language"])
        ].join(" ").toLowerCase();

        return searchable.includes(search);

    });

    tbody.innerHTML = "";

    el("liveCount").textContent =
        "Showing " + filtered.length +
        " of " + liveNdrData.length + " live NDR records";


    if (filtered.length === 0) {

        tbody.innerHTML =
            '<tr><td colspan="6">No live NDR records found</td></tr>';

        return;

    }


    for (const item of filtered) {

        const tr = document.createElement("tr");

        const values = [
            getField(item, ["ndr_id", "id"]),
            getField(item, ["awb", "awb_number"]),
            getField(item, ["brand", "brand_name"]),
            getField(item, ["reason_code", "reason"]),
            getField(item, ["courier_remark", "courier_remarks", "remark"]),
            getField(item, ["language"])
        ];

        for (const value of values) {

            const td = document.createElement("td");
            td.textContent = String(value);
            tr.appendChild(td);

        }

        tbody.appendChild(tr);

    }

}


async function loadLiveNdr() {

    el("liveRows").innerHTML =
        '<tr><td colspan="6">Loading live NDR...</td></tr>';

    el("liveCount").textContent =
        "Connecting to TMS...";

    try {

        const d = await getJSON("/api/ops/live-ndr");

        liveNdrData = Array.isArray(d.ndr) ? d.ndr : [];

        renderLiveNdr();

    } catch (error) {

        liveNdrData = [];

        el("liveCount").textContent =
            "Live NDR could not be loaded";

        el("liveRows").innerHTML =
            '<tr><td colspan="6" class="error">' +
            safe(error.message) +
            '</td></tr>';

    }

}


// --------------------------------------------------
// LOAD CONVERSATIONS
// --------------------------------------------------


async function loadRows() {
    const status = encodeURIComponent(el("status").value);
    const q = encodeURIComponent(el("search").value);

    const d = await getJSON(
        `/api/ops/conversations?status=${status}&q=${q}`
    );

    const tbody = el("rows");
    tbody.innerHTML = "";

    if (!Array.isArray(d.conversations) || d.conversations.length === 0) {
        tbody.innerHTML =
            '<tr><td colspan="8">No conversations found</td></tr>';
        return;
    }

    const seenAwbs = new Set();

    for (const item of d.conversations) {
        const isLatest = !seenAwbs.has(item.awb);
        seenAwbs.add(item.awb);

        const tr = document.createElement("tr");

        tr.innerHTML = `
            <td>${safe(item.awb)}</td>
            <td>${isLatest ? "LATEST" : "PREVIOUS"}</td>
            <td>${safe(item.status)}</td>
            <td>${safe(item.language)}</td>
            <td>${safe(item.outcome || "-")}</td>
            <td>${safe(item.message_count)}</td>
            <td>${safe(item.created_at)}</td>
            <td></td>
        `;

        const actionCell = tr.lastElementChild;

        const viewButton = document.createElement("button");
        viewButton.textContent = "View";
        viewButton.style.marginRight = "8px";
        viewButton.addEventListener("click", () => showHistory(item.id));

        const takeoverButton = document.createElement("button");
        takeoverButton.textContent = "Takeover";
        takeoverButton.addEventListener("click", () => takeover(item.id));

        actionCell.appendChild(viewButton);
        actionCell.appendChild(takeoverButton);
        tbody.appendChild(tr);
    }
}


// --------------------------------------------------
// VIEW CONVERSATION HISTORY AND TMS TIMELINE
// --------------------------------------------------

async function showHistory(id) {
    try {
        const d = await getJSON(
            "/api/conversations/" + encodeURIComponent(id)
        );

        el("detail").hidden = false;

        el("history").textContent = (d.messages || [])
            .map(m => m.role.toUpperCase() + ": " + m.text)
            .join("\\n\\n");

        el("shipmentTimeline").textContent = "Loading TMS timeline...";

        try {
            const timelineData = await getJSON(
                "/api/ops/conversations/" +
                encodeURIComponent(id) + "/timeline"
            );

            const events = timelineData.timeline || [];

            el("shipmentTimeline").textContent = events.length
                ? events.map(item =>
                    (item.at || "") + " | " +
                    item.event + " | " +
                    item.detail
                ).join("\\n\\n")
                : "No TMS timeline events found.";

        } catch (timelineError) {
            el("shipmentTimeline").textContent =
                "TMS timeline unavailable: " + timelineError.message;
        }

        el("detail").scrollIntoView({behavior: "smooth"});

    } catch (error) {
        alert("History error: " + error.message);
    }
}


// --------------------------------------------------
// HUMAN TAKEOVER
// --------------------------------------------------

async function takeover(id) {

    if (!confirm(
        "Assign this conversation for human review?"
    )) {
        return;
    }

    try {

        await getJSON(
            "/api/ops/conversations/" +
            encodeURIComponent(id) +
            "/takeover",
            {
                method: "POST"
            }
        );

        alert("Human takeover recorded");

        await loadAll();

    } catch (error) {

        alert("Takeover failed: " + error.message);

    }

}


// --------------------------------------------------
// LOAD EVERYTHING
// --------------------------------------------------

async function loadAll() {

    el("rows").innerHTML =
        '<tr><td colspan="7">Loading...</td></tr>';

    await Promise.all([
        loadMetrics(),
        loadRows(),
        loadLiveNdr()
    ].map(p => p.catch(error => {
        console.error("Dashboard loading error:", error);
    })));

}


// --------------------------------------------------
// EVENTS
// --------------------------------------------------

el("refreshBtn").addEventListener(
    "click",
    loadAll
);

el("liveRefreshBtn").addEventListener(
    "click",
    loadLiveNdr
);

el("liveSearch").addEventListener(
    "input",
    renderLiveNdr
);

el("status").addEventListener(
    "change",
    loadRows
);

el("search").addEventListener(
    "input",
    loadRows
);


// INITIAL LOAD

loadAll();

</script>

</body>
</html>
"""
