"""End-to-end smoke test of the SOP workflow: python smoke_test.py  (needs: pip install httpx)"""
import os

if os.path.exists("smoke_test.db"):  # leftover from a run that stopped on a failed check
    os.remove("smoke_test.db")
os.environ["DATABASE_URL"] = "sqlite:///./smoke_test.db"
os.environ["DEMO_PASSWORD"] = "smoke-pass"

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

M_IN = "10000000-0000-4000-8000-000000000007"  # active: used for the in-house path
M_OUT = "10000000-0000-4000-8000-000000000008"  # active: used for the outside path
M_BROKEN = "10000000-0000-4000-8000-000000000001"  # seeded as broken_down


def check(cond, label):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        raise SystemExit(1)


with TestClient(main.app) as c:
    def login(u):
        r = c.post("/api/auth/login", json={"username": u, "password": "smoke-pass"})
        check(r.status_code == 200, f"login {u}")
        return {"Authorization": "Bearer " + r.json()["token"]}

    def call(method, path, who, expect, label, body=None):
        r = c.request(method, path, headers=who, json=body)
        check(r.status_code == expect, f"{label} ({r.status_code})")
        return r.json() if r.content else None

    def upload(ticket, who, kind, data, expect, label, name="doc.pdf"):
        r = c.post(f"/api/tickets/{ticket}/files", params={"kind": kind, "filename": name}, content=data, headers=who)
        check(r.status_code == expect, f"{label} ({r.status_code})")
        return r.json() if r.status_code == 201 else None

    def tickets(who=None):
        return {t["ticket_id"]: t for t in c.get("/api/bootstrap", headers=who or mgmt).json()["tickets"]}

    def machine_status(mid):
        return next(m["status"] for m in c.get("/api/bootstrap", headers=mgmt).json()["machines"] if m["machine_id"] == mid)

    check(c.get("/api/bootstrap").status_code == 401, "bootstrap needs login")
    check(c.post("/api/auth/login", json={"username": "ramesh", "password": "x"}).status_code == 401, "bad password rejected")
    site, deo, mech, pm = login("ramesh"), login("deepak"), login("vikram"), login("meera")
    store, central, mgmt = login("suresh"), login("ananya"), login("rajeshwari")
    PDF, PNG = b"%PDF-1.4\n%smoke\n", b"\x89PNG\r\n\x1a\nfakeimage"
    mech_boot = c.get("/api/bootstrap", headers=mech).json()
    check("pending_vendor_dispatch" in mech_boot["task_statuses"], "mech My tasks includes vendor dispatch stage")
    check(
        mech_boot["stage_labels"]["pending_vendor_dispatch"] == "Send machine to vendor",
        "bootstrap carries stage labels",
    )
    check(mech_boot.get("app_version") == main.APP_UI_VERSION, "bootstrap exposes app version for deploy checks")
    st = mech_boot.get("server_time", "")
    check(st.endswith(("Z", "+00:00")) and abs((main._now() - main.datetime.fromisoformat(st)).total_seconds()) < 60, "bootstrap carries timezone-aware server time")
    check(isinstance(mech_boot.get("my_tasks"), list), "bootstrap returns my_tasks queue")

    # --- SOP 1: reporting ---------------------------------------------------
    call("POST", "/api/tickets/create", central, 403, "central store cannot report", {"machine_id": M_IN})
    call("POST", "/api/tickets/create", mech, 403, "mechanical engineer cannot report", {"machine_id": M_IN})
    t1 = call("POST", "/api/tickets/create", deo, 201, "DEO reports breakdown", {"machine_id": M_IN})["ticket_id"]
    call("POST", "/api/tickets/create", site, 409, "duplicate active breakdown blocked", {"machine_id": M_IN})
    check(machine_status(M_IN) == "broken_down", "machine marked broken")

    # --- Board and history are for management and the P&M In-charge only ----
    for who, name in ((site, "Sr civil engineer"), (deo, "DEO"), (mech, "mechanical engineer"), (store, "site store"), (central, "central store")):
        call("GET", f"/api/tickets/{t1}/events", who, 403, f"{name} cannot read ticket history")
    call("GET", f"/api/tickets/{t1}/events", pm, 200, "P&M In-charge reads ticket history")
    call("GET", f"/api/tickets/{t1}/events", mgmt, 200, "management reads ticket history")
    check(c.get("/api/export/events.csv", headers=mech).status_code == 403, "export activity log blocked for mech")
    ev_csv = c.get("/api/export/events.csv", headers=mgmt)
    check(
        ev_csv.status_code == 200
        and ev_csv.headers["content-type"].startswith("text/csv")
        and "done_by" in ev_csv.text,
        "management downloads activity log csv",
    )
    tk_csv = c.get("/api/export/tickets.csv", headers=pm)
    check(tk_csv.status_code == 200 and "ticket_id" in tk_csv.text and t1 in tk_csv.text, "P&M downloads breakdown register csv")
    one_csv = c.get(f"/api/tickets/{t1}/events.csv", headers=mgmt)
    check(one_csv.status_code == 200 and str(t1) in one_csv.text, "single-ticket history csv")
    check(c.get("/api/export/machines.csv", headers=mgmt).status_code == 200, "machine summary csv")
    check(c.get("/api/export/stage-metrics.csv", headers=mgmt).status_code == 200, "stage metrics csv")
    all_ids = set(tickets())
    check(set(tickets(pm)) == all_ids, "P&M In-charge receives every ticket")
    check(tickets(site) == {}, "Sr civil engineer receives no ticket list")
    mech_view = c.get("/api/bootstrap", headers=mech).json()
    check(
        {t["ticket_id"] for t in mech_view["tickets"]} == {t["ticket_id"] for t in mech_view["my_tasks"]}
        and len(mech_view["tickets"]) < len(all_ids),
        "mechanical engineer receives only the tickets waiting on them",
    )
    check(tickets()[t1]["created_at"].endswith(("Z", "+00:00")), "timestamps carry a timezone")

    # --- SOP 2-6: in-house path with requisition ---------------------------
    inspect = {"issue_description": "Hydraulic hose burst", "repair_venue": "in_house"}
    call("PUT", f"/api/tickets/{t1}/inspect", site, 403, "sr civil engineer cannot inspect", inspect)
    call("PUT", f"/api/tickets/{t1}/clear", mech, 409, "cannot clear before repair")
    call("PUT", f"/api/tickets/{t1}/inspect", mech, 200, "mechanical engineer inspects (in-house)", inspect)
    call("PUT", f"/api/tickets/{t1}/inspect", pm, 409, "cannot inspect twice", inspect)
    call("PUT", f"/api/tickets/{t1}/parts-check", mech, 422, "requisition needs parts list", {"available": False})
    pfile = upload(t1, mech, "parts_request", PDF, 201, "optional parts request attachment")
    upload(t1, central, "parts_request", PDF, 403, "central store cannot attach parts request file")
    call("PUT", f"/api/tickets/{t1}/parts-check", mech, 200, "parts missing -> requisition", {"available": False, "parts_required": "Hose 1in x2"})
    upload(t1, mech, "parts_request", PDF, 409, "parts request file cannot be added after submit")
    check(any(f["kind"] == "parts_request" for f in tickets()[t1]["files"]), "parts request file stays on ticket for central store")
    central_task = next(x for x in c.get("/api/bootstrap", headers=central).json()["my_tasks"] if x["ticket_id"] == t1)
    check(any(f["kind"] == "parts_request" for f in central_task.get("files", [])), "central my_tasks includes parts_request file")
    tp = call("POST", "/api/tickets/create", site, 201, "PM requisition path", {"machine_id": M_OUT})["ticket_id"]
    call("PUT", f"/api/tickets/{tp}/inspect", pm, 200, "P&M inspects in-house", inspect)
    upload(tp, pm, "parts_request", PNG, 201, "P&M attaches PNG before requisition", name="battery.png")
    call("PUT", f"/api/tickets/{tp}/parts-check", pm, 200, "P&M sends parts request", {"available": False, "parts_required": "Batteries DDD"})
    ct2 = next(x for x in c.get("/api/bootstrap", headers=central).json()["my_tasks"] if x["ticket_id"] == tp)
    check(
        any(f["kind"] == "parts_request" and f.get("content_type") == "image/png" for f in ct2.get("files", [])),
        "central sees Meera PNG on requisition ticket",
    )
    call("PUT", f"/api/tickets/{t1}/dispatch", mech, 403, "mechanical cannot dispatch", {"dispatch_details": "x", "eta_date": "2030-01-01"})
    call("PUT", f"/api/tickets/{t1}/dispatch", central, 422, "dispatch needs uploaded documents", {"dispatch_details": "Truck MH12-1234", "eta_date": "2030-01-01"})
    dfile = upload(t1, central, "dispatch", PDF, 201, "central store attaches dispatch challan")
    check(c.delete(f"/api/files/{dfile['file_id']}", headers=mech).status_code == 403, "mech cannot delete dispatch file")
    check(c.delete(f"/api/files/{dfile['file_id']}", headers=central).status_code == 200, "central store removes wrong dispatch file")
    upload(t1, central, "dispatch", PDF, 201, "central store re-attaches dispatch challan")
    call("PUT", f"/api/tickets/{t1}/dispatch", central, 200, "central store dispatches", {"dispatch_details": "Truck MH12-1234", "eta_date": "2030-01-01"})
    call("PUT", f"/api/tickets/{t1}/receive", central, 403, "central store cannot confirm receipt")
    call("PUT", f"/api/tickets/{t1}/receive", mech, 403, "mech cannot confirm receipt")
    check(tickets()[t1]["requisition_by"] == mech_boot["me"]["user_id"], "requisition tied to raiser")  # mech no longer sees t1: it left their queue
    in_transit = [x for x in c.get("/api/bootstrap", headers=store).json()["my_tasks"] if x["ticket_id"] == t1]
    check(len(in_transit) == 1, "in-transit ticket in site store my_tasks")
    call("PUT", f"/api/tickets/{t1}/receive", store, 200, "site store confirms receipt")
    check(tickets()[t1]["parts_received_note"] == "Received at site", "receipt on ticket card when no GRN")
    call("PUT", f"/api/tickets/{t1}/clear", store, 403, "site store cannot clear breakdown")
    call("PUT", f"/api/tickets/{t1}/clear", mech, 200, "mechanical confirms cleared")
    check(machine_status(M_IN) == "active", "machine active after clearance")
    check(tickets()[t1]["status"] == "closed", "clearing closes the report automatically")
    raw_events = c.get("/api/tickets/%s/events" % t1, headers=mgmt).json()
    check(raw_events[0]["actor_role"] == "deo" and raw_events[-1]["actor_role"] == "mech_engineer", "events carry the author's role")
    ev = [e["to_status"] for e in raw_events]
    check(ev ==["pending_inspection", "pending_parts_check", "pending_dispatch", "in_transit", "repair_in_progress", "cleared", "closed"], "event log follows SOP")
    check(tickets()[t1]["root_cause"] == "Hydraulic hose burst" and tickets()[t1]["downtime_hours"] >= 0, "inspection findings become the root cause")
    check(
        [e["type"] for e in raw_events]
        == ["breakdown.reported", "inspection.completed_in_house", "parts.requested", "parts.dispatched", "parts.received", "repair.cleared", "record.closed"],
        "events carry stable type codes",
    )
    check(all(e["phase"] and e["tone"] in ("success", "pending", "problem") for e in raw_events), "events carry phase and tone")
    check(raw_events[1]["payload"] == {"venue": "in_house"} and raw_events[1]["note"] == "Hydraulic hose burst", "inspection: clean note plus structured payload")
    check(raw_events[2]["note"] == "Hose 1in x2", "no display prefix is stored in notes")
    check(raw_events[3]["payload"] == {"eta_date": "2030-01-01"} and raw_events[4]["note"] == "Received at site", "dispatch keeps its ETA; receipt without GRN still has a history note")
    check(raw_events[-1]["note"] == "Hydraulic hose burst", "closure event carries the root cause as its note")

    # --- Parts: central store supplies or asks site to buy; wrong parts loop back -----------
    M_ROLLER = "10000000-0000-4000-8000-000000000006"

    def requisition(machine, label):
        tid = call("POST", "/api/tickets/create", site, 201, f"{label}: report", {"machine_id": machine})["ticket_id"]
        call("PUT", f"/api/tickets/{tid}/inspect", mech, 200, f"{label}: inspect", inspect)
        call("PUT", f"/api/tickets/{tid}/parts-check", mech, 200, f"{label}: requisition", {"available": False, "parts_required": "Pump seal kit"})
        return tid

    def stages(tid):
        return [e["to_status"] for e in c.get(f"/api/tickets/{tid}/events", headers=mgmt).json()]

    # A: central store asks the site to purchase; a wrong part is exchanged through the site store
    a = requisition(M_IN, "local purchase")
    call("PUT", f"/api/tickets/{a}/wrong-parts", mech, 409, "wrong parts only at site store GRN", {"note": "wrong size"})
    call("PUT", f"/api/tickets/{a}/local-purchase", mech, 409, "cannot order locally before central store asks", {"note": "ordered", "eta_date": "2030-01-01"})
    call("PUT", f"/api/tickets/{a}/request-local-purchase", mech, 403, "mech cannot ask for a local purchase", {"note": "buy at site"})
    call("PUT", f"/api/tickets/{a}/request-local-purchase", central, 422, "local purchase request needs a remark", {"note": ""})
    call("PUT", f"/api/tickets/{a}/request-local-purchase", central, 200, "central store asks site to purchase", {"note": "Not in central stock, buy at site"})
    check(tickets()[a]["status"] == "pending_local_purchase" and tickets()[a]["parts_source"] == "local", "ticket goes back to the mechanical team")
    check(any(x["ticket_id"] == a for x in c.get("/api/bootstrap", headers=mech).json()["my_tasks"]), "local purchase sits in the mechanical queue")
    check(not any(x["ticket_id"] == a for x in c.get("/api/bootstrap", headers=central).json()["my_tasks"]), "and has left the central store queue")
    call("PUT", f"/api/tickets/{a}/dispatch", central, 409, "central store cannot dispatch after handing over", {"dispatch_details": "Dispatched anyway", "eta_date": "2030-01-01"})
    call("PUT", f"/api/tickets/{a}/local-purchase", central, 403, "central store cannot confirm the local order", {"note": "ordered", "eta_date": "2030-01-01"})
    call("PUT", f"/api/tickets/{a}/local-purchase", mech, 200, "mech confirms parts ordered locally", {"note": "Ordered from Patel Hydraulics", "eta_date": "2030-01-01"})
    check(tickets()[a]["status"] == "in_transit" and tickets()[a]["dispatch_details"].startswith("Ordered locally"), "site store now expects the local parts")
    call("PUT", f"/api/tickets/{a}/receive", store, 422, "reject at GRN needs a proper remark", {"accepted": False, "note": "no"})
    call(
        "PUT",
        f"/api/tickets/{a}/receive",
        store,
        200,
        "site store rejects wrong part at GRN, exchange requested",
        {"accepted": False, "note": "Seal kit is for another model, exchange requested", "eta_date": "2030-01-02"},
    )
    check(tickets()[a]["status"] == "in_transit" and tickets()[a]["parts_issue_note"], "local exchange stays with site store")
    call("PUT", f"/api/tickets/{a}/receive", store, 200, "site store accepts exchanged part", {"accepted": True, "note": "Entry GRN-501"})
    check(tickets()[a]["parts_received_note"] == "Entry GRN-501", "GRN stored for board display")
    check(tickets()[a]["status"] == "repair_in_progress" and tickets()[a]["parts_issue_note"] is None, "issue note cleared once replaced")
    call("PUT", f"/api/tickets/{a}/wrong-parts", mech, 409, "mech cannot report wrong parts at workshop", {"note": "wrong size"})
    call("PUT", f"/api/tickets/{a}/clear", mech, 200, "mech installs and clears")
    check(stages(a) == ["pending_inspection", "pending_parts_check", "pending_dispatch", "pending_local_purchase", "in_transit",
                        "in_transit", "repair_in_progress", "cleared", "closed"], "event log shows local purchase and GRN exchange")

    # B: central store supplies; wrong part goes back to central store, then corrected
    b = requisition(M_ROLLER, "central supply")
    upload(b, central, "dispatch", PDF, 201, "central supply: dispatch challan")
    call("PUT", f"/api/tickets/{b}/dispatch", central, 200, "central supply: dispatched", {"dispatch_details": "Dispatched from central store", "eta_date": "2030-01-01"})
    check(tickets()[b]["parts_source"] == "central", "parts source recorded as central")
    call(
        "PUT",
        f"/api/tickets/{b}/receive",
        store,
        200,
        "central supply: site store rejects wrong parts at GRN",
        {"accepted": False, "note": "Wrong bearing received, sent back to central store"},
    )
    check(tickets()[b]["status"] == "pending_dispatch" and tickets()[b]["parts_issue_note"], "wrong parts return to central store")
    call("PUT", f"/api/tickets/{b}/dispatch", central, 422, "replacement dispatch needs a new challan", {"dispatch_details": "Correct bearing dispatched", "eta_date": "2030-02-01"})
    upload(b, central, "dispatch", PDF, 201, "central supply: replacement dispatch challan")
    call("PUT", f"/api/tickets/{b}/dispatch", central, 200, "central store sends the correct item", {"dispatch_details": "Correct bearing dispatched", "eta_date": "2030-02-01"})
    call("PUT", f"/api/tickets/{b}/receive", store, 200, "site store receives the correct item")
    call("PUT", f"/api/tickets/{b}/clear", mech, 200, "mech installs and clears")
    check(stages(b).count("pending_dispatch") == 2 and stages(b)[-1] == "closed", "event log shows the return to central store")

    # C: parts taken from the site store never had a requisition, so there is nothing to send back
    cc = call("POST", "/api/tickets/create", site, 201, "site-store repair: report", {"machine_id": M_IN})["ticket_id"]
    call("PUT", f"/api/tickets/{cc}/inspect", mech, 200, "site-store repair: inspect", inspect)
    call("PUT", f"/api/tickets/{cc}/parts-check", mech, 200, "site-store repair: parts in stock", {"available": True})
    call("PUT", f"/api/tickets/{cc}/wrong-parts", mech, 409, "no wrong-parts loop without a requisition", {"note": "wrong size part"})
    call("PUT", f"/api/tickets/{cc}/clear", mech, 200, "site-store repair: cleared")

    # D: three parts on one breakdown, each on its own path; repair is held until the last one is received
    d = call("POST", "/api/tickets/create", site, 201, "multi-part: report", {"machine_id": M_IN})["ticket_id"]
    call("PUT", f"/api/tickets/{d}/inspect", mech, 200, "multi-part: inspect", inspect)
    call("PUT", f"/api/tickets/{d}/parts-check", mech, 200, "multi-part: requisition", {"available": False, "parts": ["Hose", "Seal kit", "Filter"]})
    hose, seal, filt = [p["part_id"] for p in tickets()[d]["parts"]]
    check(tickets()[d]["status"] == "pending_dispatch" and len(tickets()[d]["parts"]) == 3, "three parts tracked on one ticket")
    upload(d, central, "dispatch", PDF, 201, "multi-part: dispatch challan")
    call("PUT", f"/api/tickets/{d}/dispatch", central, 422, "multi-part: must say which part", {"dispatch_details": "Truck 1", "eta_date": "2030-01-01"})
    call("PUT", f"/api/tickets/{d}/dispatch", central, 200, "multi-part: hose dispatched", {"dispatch_details": "Truck 1", "eta_date": "2030-01-01", "part_id": hose})
    check(tickets()[d]["status"] == "pending_dispatch", "ticket still waits on central store for the other parts")
    call("PUT", f"/api/tickets/{d}/request-local-purchase", central, 200, "multi-part: filter bought locally", {"note": "Buy at site", "part_id": filt})
    call("PUT", f"/api/tickets/{d}/dispatch", central, 200, "multi-part: seal kit dispatched", {"dispatch_details": "Truck 2", "eta_date": "2030-01-05", "part_id": seal})
    check(tickets()[d]["status"] == "pending_local_purchase", "ticket now waits on the local purchase")
    check(any(x["ticket_id"] == d for x in c.get("/api/bootstrap", headers=mech).json()["my_tasks"]), "mech queue has the local purchase")
    check(not any(x["ticket_id"] == d for x in c.get("/api/bootstrap", headers=central).json()["my_tasks"]), "central store queue is empty for it")
    call("PUT", f"/api/tickets/{d}/local-purchase", mech, 200, "multi-part: filter ordered", {"note": "Ordered from Patel", "eta_date": "2030-01-03", "part_id": filt})
    check(tickets()[d]["status"] == "in_transit" and tickets()[d]["eta_date"] == "2030-01-05", "in transit until the last ETA")
    call("PUT", f"/api/tickets/{d}/receive", store, 422, "multi-part: GRN must say which part", {"accepted": True})
    call("PUT", f"/api/tickets/{d}/receive", store, 200, "multi-part: hose received", {"accepted": True, "part_id": hose})
    call("PUT", f"/api/tickets/{d}/receive", store, 200, "multi-part: filter rejected", {"accepted": False, "note": "Wrong thread size", "eta_date": "2030-01-08", "part_id": filt})
    call("PUT", f"/api/tickets/{d}/receive", store, 200, "multi-part: seal kit received", {"accepted": True, "part_id": seal})
    check(tickets()[d]["status"] == "in_transit", "repair held while the filter exchange is outstanding")
    call("PUT", f"/api/tickets/{d}/clear", mech, 409, "multi-part: cannot clear before all parts are in")
    call("PUT", f"/api/tickets/{d}/receive", store, 200, "multi-part: filter exchange received", {"accepted": True, "part_id": filt})
    check(tickets()[d]["status"] == "repair_in_progress" and tickets()[d]["parts_issue_note"] is None, "repair starts once every part is in")
    call("PUT", f"/api/tickets/{d}/clear", mech, 200, "multi-part: cleared")

    # E: one part is in the site store, two must come from central; the stock part counts as already in
    e = call("POST", "/api/tickets/create", site, 201, "partial stock: report", {"machine_id": M_IN})["ticket_id"]
    call("PUT", f"/api/tickets/{e}/inspect", mech, 200, "partial stock: inspect", inspect)
    call("PUT", f"/api/tickets/{e}/parts-check", mech, 422, "partial stock: something must come from central", {"available": False, "stock_parts": ["Hose"]})
    call("PUT", f"/api/tickets/{e}/parts-check", mech, 200, "partial stock: requisition", {"available": False, "parts": ["Seal kit", "Filter"], "stock_parts": ["Hose"]})
    pe = tickets()[e]
    check(
        pe["status"] == "pending_dispatch"
        and [(p["name"], p["state"], p["source"]) for p in pe["parts"]]
        == [("Hose", "received", "site"), ("Seal kit", "pending_dispatch", None), ("Filter", "pending_dispatch", None)],
        "site-store part is recorded as already received",
    )
    check(pe["parts_required"] == "Seal kit; Filter", "central store is only asked for the missing parts")
    check(not any(x["ticket_id"] == e for x in c.get("/api/bootstrap", headers=store).json()["my_tasks"]), "site store has nothing to confirm for the stock part")
    upload(e, central, "dispatch", PDF, 201, "partial stock: challan")
    for part in pe["parts"][1:]:
        call("PUT", f"/api/tickets/{e}/dispatch", central, 200, f"partial stock: {part['name']} dispatched", {"dispatch_details": "Truck", "eta_date": "2030-01-01", "part_id": part["part_id"]})
        call("PUT", f"/api/tickets/{e}/receive", store, 200, f"partial stock: {part['name']} received", {"accepted": True, "part_id": part["part_id"]})
    check(tickets()[e]["status"] == "repair_in_progress", "repair starts once the ordered parts are in")
    ev_e = c.get(f"/api/tickets/{e}/events", headers=mgmt).json()
    check(ev_e[2]["note"] == "Seal kit; Filter" and ev_e[2]["payload"]["from_site_store"] == ["Hose"], "history records what came from the site store")
    call("PUT", f"/api/tickets/{e}/clear", mech, 200, "partial stock: cleared")

    # --- SOP 7: outside path with quotation approval -----------------------
    # finish the PM requisition ticket so its machine is free for the outside path
    upload(tp, central, "dispatch", PDF, 201, "PM requisition ticket: challan")
    call("PUT", f"/api/tickets/{tp}/dispatch", central, 200, "PM requisition ticket: dispatched", {"dispatch_details": "Truck", "eta_date": "2030-01-01"})
    call("PUT", f"/api/tickets/{tp}/receive", store, 200, "PM requisition ticket: received")
    call("PUT", f"/api/tickets/{tp}/clear", pm, 200, "PM requisition ticket: cleared")
    t2 = call("POST", "/api/tickets/create", site, 201, "report second machine", {"machine_id": M_OUT})["ticket_id"]
    call("PUT", f"/api/tickets/{t2}/inspect", pm, 200, "P&M in-charge inspects (outside)", {"issue_description": "Engine overhaul", "repair_venue": "outside"})
    check(tickets()[t2]["status"] == "quotation_requested", "outside inspect waits for vendor RFQ remarks")
    upload(t2, mech, "quotation_request", PDF, 201, "request-support file", name="../evil name?.pdf")
    upload(t2, mech, "quotation", PDF, 409, "vendor quote upload only after RFQ continue")
    call(
        "PUT",
        f"/api/tickets/{t2}/quotation-request/continue",
        mech,
        200,
        "RFQ logged — awaiting vendor quote",
        {"note": "Asked Shree Works for engine overhaul quote; will submit when received"},
    )
    check(tickets()[t2]["status"] == "pending_quotation", "moves to submit-to-management after RFQ remarks")
    upload(t2, site, "quotation", PDF, 403, "site office cannot attach quotation")
    upload(t2, mech, "quotation", b"just text", 415, "non PDF/JPG/PNG rejected")
    upload(t2, mech, "quotation", b"%PDF" + b"0" * (5 * 1024 * 1024), 413, "file over 5 MB rejected")
    upload(t2, mech, "bill", PDF, 403, "mechanical engineer cannot attach bill")
    qfile = upload(t2, mech, "quotation", PDF, 201, "quotation document attached")
    quote = {"quote_details": "Engine overhaul per attached quotation from Shree Works"}
    call("PUT", f"/api/tickets/{t2}/quotation", mech, 200, "quotation submitted", quote)
    upload(t2, mech, "quotation", PDF, 409, "cannot attach after submission")
    att = tickets()[t2]["files"]
    kinds = {f["kind"] for f in att}
    check(kinds == {"quotation", "quotation_request"}, "request-support and vendor quotation kept separate")
    check(any(f["filename"] == "evil name_.pdf" and f["kind"] == "quotation_request" for f in att), "request file safe name")
    dl = c.get(f"/api/files/{qfile['file_id']}", headers=mgmt)
    check(dl.status_code == 200 and dl.content == PDF and dl.headers["content-type"] == "application/pdf", "management downloads the quotation")
    check(c.get(f"/api/files/{qfile['file_id']}").status_code == 401, "download needs login")
    call("PUT", f"/api/tickets/{t2}/approval", pm, 403, "only management approves", {"approved": True})
    call("PUT", f"/api/tickets/{t2}/approval", mgmt, 422, "rejection needs a reason", {"approved": False})
    call("PUT", f"/api/tickets/{t2}/approval", mgmt, 200, "management rejects", {"approved": False, "note": "Too high"})
    check(tickets()[t2]["status"] == "pending_quotation" and tickets()[t2]["approval_note"] == "Too high", "rejected quote returns to submit step")
    t2_events = c.get(f"/api/tickets/{t2}/events", headers=mgmt).json()
    rej = [e for e in t2_events if e["type"] == "quotation.rejected"]
    check(len(rej) == 1 and rej[0]["tone"] == "problem" and rej[0]["note"] == "Too high", "rejection is a problem event with the bare reason as its note")
    call(
        "PUT",
        f"/api/tickets/{t2}/quotation",
        mech,
        200,
        "revised quotation",
        {"quote_details": "Revised quotation per attached PDF from Shree Works"},
    )
    call("PUT", f"/api/tickets/{t2}/approval", mgmt, 200, "management approves", {"approved": True})
    check(tickets()[t2]["status"] == "pending_vendor_dispatch", "approval waits for vendor dispatch")
    call(
        "PUT",
        f"/api/tickets/{t2}/vendor-dispatch",
        pm,
        200,
        "machine sent to vendor",
        {"sent_to_vendor": True, "note": "Low-bed MH-14 to Shree Works, 12 Oct"},
    )
    call("PUT", f"/api/tickets/{t2}/clear", mech, 409, "outside repair uses vehicle receipt not clear")
    call(
        "PUT",
        f"/api/tickets/{t2}/vehicle-receive",
        pm,
        200,
        "vehicle received at site",
        {"note": "Returned on low-bed 18 Oct, test run OK"},
    )
    t3 = call("POST", "/api/tickets/create", site, 201, "can re-report after clearance, before closure", {"machine_id": M_OUT})["ticket_id"]
    upload(t3, pm, "bill", PDF, 409, "bill only on cleared outside repairs")
    row2 = tickets()[t2]
    check(row2["status"] == "closed" and row2["root_cause"], "outside repair closes automatically on vehicle receipt")

    # --- SLA and metrics ---------------------------------------------------
    tk = tickets()
    seeded = {k[-3:]: v for k, v in tk.items()}
    check(seeded["101"]["is_overdue"] is True, "3h20m-old inspection is past SLA")
    check(seeded["102"]["is_overdue"] is False and seeded["102"]["sla_due_at"], "40m-old inspection within SLA")
    check(seeded["103"]["is_overdue"] is False, "dispatch within SLA")
    check(tk[t1]["sla_due_at"] is None, "closed ticket has no SLA")
    m = c.get("/api/dashboard/metrics", headers=pm).json()
    check(m["overdue_by_stage"].get("pending_inspection") == 1, "overdue counts by stage")
    check(m["closed_tickets"] >= 7, f"closed count (incl. 5 seeded past repairs) {m['closed_tickets']}")  # tests above close more
    past = [t for t in tk.values() if t["machine_id"] == M_BROKEN]
    in_year = [t for t in past if (main._now() - main.datetime.fromisoformat(t["created_at"])).days <= 365]
    check(len(past) == 5 and len(in_year) == 4, "seed gives machine 1 four breakdowns in the last year and one older")
    check(m["tickets_by_stage"]["pending_vendor_dispatch"] == 1 and "pending_inspection" in m["stage_average_hours"], "stage counts and averages")
    check(m["average_downtime_hours"] is not None, "average downtime computed")

    # --- old rows (display text in notes, no type) are cleaned up once at startup --------
    with main.SessionLocal() as db:
        legacy_ticket = next(iter(tickets()))
        db.add(main.TicketEvent(ticket_id=legacy_ticket, actor_id=main.U_MECH, from_status="pending_approval",
                                to_status="pending_quotation", note="Rejected: price too high", event_type="x"))
        db.add(main.TicketEvent(ticket_id=legacy_ticket, actor_id=main.U_MECH, from_status="in_transit",
                                to_status="repair_in_progress", note="Spares received at site"))
        db.commit()
        db.query(main.TicketEvent).filter(main.TicketEvent.ticket_id == legacy_ticket, main.TicketEvent.note.in_(
            ["Rejected: price too high", "Spares received at site"])).update({"event_type": None, "phase": None, "tone": None}, synchronize_session=False)
        db.commit()
    main.backfill_event_types()
    legacy = [e for e in c.get(f"/api/tickets/{legacy_ticket}/events", headers=mgmt).json() if e["type"] in ("quotation.rejected", "parts.received")]
    check({(e["type"], e["note"]) for e in legacy} >= {("quotation.rejected", "price too high"), ("parts.received", None)}, "legacy notes are classified and stripped of display text")

    # --- administration: users, sites, machines ------------------------------
    admin = login("admin")
    for who, name in ((site, "site office"), (mech, "mechanical"), (mgmt, "management"), (central, "central store")):
        call("GET", "/api/admin/overview", who, 403, f"{name} cannot open administration")
    ov = call("GET", "/api/admin/overview", admin, 200, "admin opens administration")
    check({s["name"] for s in ov["sites"]} >= {"Site A", "Site B"}, "demo has two sites")
    check(call("GET", "/api/bootstrap", admin, 200, "admin bootstrap")["my_tasks"] == [], "admin has no workflow tasks")
    call("POST", "/api/tickets/create", admin, 403, "admin cannot report breakdowns", {"machine_id": M_IN})
    call("POST", "/api/reset-demo", admin, 403, "admin is not management (reset)")
    site_c = call("POST", "/api/admin/sites", admin, 201, "admin adds a site", {"name": "Site C"})["site_id"]
    call("POST", "/api/admin/sites", admin, 409, "duplicate site name blocked", {"name": "site c"})
    mc = call("POST", "/api/admin/machines", admin, 201, "admin adds a machine", {"name": "Crane C1", "location": "Yard", "site_id": site_c, "asset_code": "CR-001", "make_model": "Liebherr"})["machine_id"]
    call("POST", "/api/admin/machines", admin, 409, "duplicate asset code blocked", {"name": "Other", "location": "Yard", "site_id": site_c, "asset_code": "cr-001"})
    # a site-limited user only sees their own sites
    need_site = call("POST", "/api/admin/users", admin, 422, "limited role needs a site", {"name": "New Eng", "username": "neweng", "role": "site_office"})
    made = call("POST", "/api/admin/users", admin, 201, "admin adds a site engineer for Site C", {"name": "New Eng", "username": "neweng", "role": "site_office", "site_ids": [site_c]})
    temp = made["temporary_password"]
    check(len(temp) >= 8 and made["user"]["must_change_password"], "new user gets a temporary password that must be changed")
    call("POST", "/api/admin/users", admin, 409, "duplicate username blocked", {"name": "X", "username": "neweng", "role": "site_office", "site_ids": [site_c]})
    r = c.post("/api/auth/login", json={"username": "neweng", "password": temp})
    check(r.status_code == 200 and r.json()["user"]["must_change_password"], "new user logs in with the temporary password")
    neweng = {"Authorization": "Bearer " + r.json()["token"]}
    boot = c.get("/api/bootstrap", headers=neweng).json()
    check([m["machine_id"] for m in boot["machines"]] == [mc], "site-limited user sees only machines of their site")
    call("POST", "/api/tickets/create", neweng, 404, "cannot report a machine at another site", {"machine_id": M_IN})
    tc = call("POST", "/api/tickets/create", neweng, 201, "reports at their own site", {"machine_id": mc})["ticket_id"]
    check(tc in tickets(mgmt) and tc not in tickets(mech), "Site C ticket is visible to management, hidden from Site A/B staff")
    call("PUT", f"/api/tickets/{tc}/inspect", mech, 404, "Site A/B mechanical manager cannot touch a Site C ticket", {"issue_description": "Hydraulic fault found", "repair_venue": "in_house"})
    call("PUT", "/api/admin/machines/" + mc, admin, 409, "cannot retire a machine with an open breakdown", {"retired": True})
    # password change
    call("POST", "/api/auth/change-password", neweng, 422, "weak new password refused", {"current_password": temp, "new_password": "short"})
    call("POST", "/api/auth/change-password", neweng, 422, "wrong current password refused", {"current_password": "nope", "new_password": "a-long-pass-1"})
    call("POST", "/api/auth/change-password", neweng, 200, "user sets own password", {"current_password": temp, "new_password": "a-long-pass-1"})
    check(c.post("/api/auth/login", json={"username": "neweng", "password": temp}).status_code == 401, "temporary password stops working")
    r = c.post("/api/auth/login", json={"username": "neweng", "password": "a-long-pass-1"})
    check(r.status_code == 200 and not r.json()["user"]["must_change_password"], "login with the new password")
    # reassign sites, switch off, reset
    uid = made["user"]["user_id"]
    call("PUT", f"/api/admin/users/{uid}", admin, 422, "limited role cannot end up with no site", {"site_ids": []})
    call("PUT", f"/api/admin/users/{uid}", admin, 200, "admin gives the engineer Site A as well", {"site_ids": [site_c, ov["sites"][0]["site_id"]]})
    call("PUT", f"/api/admin/users/{uid}", admin, 200, "admin switches the user off", {"is_active": False})
    check(c.post("/api/auth/login", json={"username": "neweng", "password": "a-long-pass-1"}).status_code == 403, "switched-off user cannot log in")
    check(c.get("/api/bootstrap", headers=neweng).status_code == 401, "switched-off user's session stops working")
    call("PUT", f"/api/admin/users/{uid}", admin, 200, "admin switches the user back on", {"is_active": True})
    rp = call("POST", f"/api/admin/users/{uid}/reset-password", admin, 200, "admin resets a password")
    check(c.post("/api/auth/login", json={"username": "neweng", "password": rp["temporary_password"]}).status_code == 200, "reset password works once")
    # admin safeguards
    me_id = next(u["user_id"] for u in ov["users"] if u["username"] == "admin")
    call("PUT", f"/api/admin/users/{me_id}", admin, 409, "admin cannot switch off themselves", {"is_active": False})
    call("PUT", f"/api/admin/users/{me_id}", admin, 409, "admin cannot demote themselves", {"role": "management"})
    # machine import: all or nothing
    bad = "name,location,site\nGrader G1,Pit,Site C\n,Pit,Site C\n"
    r = call("POST", "/api/admin/machines/import", admin, 200, "import with a bad row", {"csv": bad})
    check(r["created"] == 0 and r["errors"], "bad import creates nothing and says why")
    good = "name,location,site,asset_code,make_model\nGrader G1,Pit,Site C,GR-1,CAT\nRoller R1,Pit,Site D,RL-1,Bomag\n"
    r = call("POST", "/api/admin/machines/import", admin, 200, "good import", {"csv": good})
    check(r["created"] == 2 and r["sites_created"] == 1, "import creates machines and the new site")
    call("POST", "/api/admin/machines/import", admin, 422, "import needs the right columns", {"csv": "a,b\n1,2\n"})
    check(any(a["action"] == "user.create" for a in call("GET", "/api/admin/overview", admin, 200, "audit trail")["audit"]), "admin actions are logged")
    check(any(m["site"] == "Site C" for m in c.get("/api/bootstrap", headers=mgmt).json()["machines"]), "management sees machines of every site")
    check("Site C - Yard" in c.get("/api/export/machines.csv", headers=mgmt).text, "exports name the site with the area")

    # --- demo reset --------------------------------------------------------
    call("POST", "/api/reset-demo", pm, 403, "only management resets")
    call("POST", "/api/reset-demo", mgmt, 200, "management resets")
    check(len(tickets()) == 13, "reset restores seed tickets")
    # The demo data must match how the app really works.
    boot = lambda h: c.get("/api/bootstrap", headers=h).json()
    check(all(boot(h)["my_tasks"] for h in (mech, central, store, mgmt)), "every working role has a demo task")
    multi = tickets()["90000000-0000-4000-8000-000000000112"]
    check(
        multi["status"] == "pending_local_purchase"
        and sorted(p["state"] for p in multi["parts"]) == ["in_transit", "pending_local_purchase", "received"],
        "demo has a breakdown with three parts at different steps",
    )
    check(all(t["status"] != "cleared" for t in tickets().values()), "no demo ticket is stuck in the transitional cleared step")
    open_machines = {t["machine_id"] for t in tickets().values() if t["status"] != "closed"}
    broken_machines = {m["machine_id"] for m in boot(pm)["machines"] if m["status"] == "broken_down"}
    check(open_machines == broken_machines, "machines are broken down exactly when they have an open breakdown")

    # Exports: readable, and only data the workflow really records.
    import csv, io  # noqa: E401

    rd = lambda path: list(csv.DictReader(io.StringIO(c.get(path, headers=pm).text.lstrip("\ufeff"))))  # noqa: E731
    reg = rd("/api/export/tickets.csv")
    dead = {"invoice_number", "closure_notes", "repair_cost", "cost_over_quote", "root_cause", "cleared_at",
            "parts_source", "dispatch_details", "status_label", "reporter_role"}
    check(not dead & set(reg[0]), "register has no unused or duplicated columns")
    row = next(r for r in reg if r["machine_name"] == "Soil Compactor SC-80")
    check(
        row["parts_received"] == "1 of 3" and "Seal kit SK-42 (on the way)" in row["parts"]
        and "Hydraulic hose 1in x2;" in row["parts"] and row["status"] == "Buy parts at site",
        "register shows each part and how many are in",
    )
    check(row["created_at"][:2] == "20" and len(row["created_at"]) == 16, "register times are plain local date and time")
    check(next(r for r in reg if r["machine_name"] == "Dump Truck DT-22")["quote_amount"] == "62000", "amounts have no trailing .0")
    hist = rd("/api/tickets/90000000-0000-4000-8000-000000000112/events.csv")
    check(
        any(e["event"] == "Parts dispatched by central store" and e["part"] == "Seal kit SK-42" and e["expected_by"] for e in hist)
        and not any("{" in v or "_" in e["event"] for e in hist for v in e.values()),
        "history export names the part and has no raw JSON or internal codes",
    )
    mach = rd("/api/export/machines.csv")
    check("total_repair_cost_inr" not in mach[0] and "machine_id" not in mach[0] and "breakdowns_last_12_months" in mach[0], "machine summary is trimmed")

main.engine.dispose()
os.remove("smoke_test.db")
print("ALL PASSED")
