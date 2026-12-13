// cal_sync: replace this importer's events inside ONE named iCloud calendar. JSON in on stdin, one JSON line out.
// It only ever opens the calendar named in the request; events are deleted only if they sit in that calendar,
// overlap the window, and carry the marker in their notes. Build: see bin/deploy.sh.
import EventKit
import Foundation

struct Event: Decodable {
    let title: String
    let allDay: Bool
    let location: String
    let notes: String
    let busy: String
    let start: Double?
    let end: Double?
    let startDay: String?
    let endDay: String?
}
struct Request: Decodable {
    let calendar: String
    let marker: String
    let window_start: Double
    let window_end: Double
    let events: [Event]
}

func finish(_ obj: [String: Any]) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys])
    FileHandle.standardOutput.write(data + Data("\n".utf8))
    exit(obj["ok"] as? Bool == true ? 0 : 1)
}
func fail(_ msg: String) -> Never { finish(["ok": false, "error": msg]) }

let input = FileHandle.standardInput.readDataToEndOfFile()
guard let req = try? JSONDecoder().decode(Request.self, from: input) else { fail("bad request JSON") }
if req.calendar.isEmpty || req.marker.isEmpty { fail("calendar name and marker are required") }

let store = EKEventStore()
let sem = DispatchSemaphore(value: 0)
var granted = false
var accessError: Error?
store.requestFullAccessToEvents { ok, err in granted = ok; accessError = err; sem.signal() }
sem.wait()
if !granted {
    fail("Calendar access not granted (System Settings > Privacy & Security > Calendars)" + (accessError.map { ": \($0.localizedDescription)" } ?? ""))
}

// Find the calendar (iCloud only); create it on iCloud when missing.
let icloud = store.sources.first { $0.sourceType == .calDAV && $0.title == "iCloud" }
var calendarCreated = false
var cal = store.calendars(for: .event).first { $0.title == req.calendar && $0.source.title == "iCloud" }
if cal == nil {
    guard let src = icloud else { fail("no iCloud calendar account found; refusing to create '\(req.calendar)' elsewhere") }
    let c = EKCalendar(for: .event, eventStore: store)
    c.title = req.calendar
    c.source = src
    do { try store.saveCalendar(c, commit: true) } catch { fail("cannot create calendar: \(error.localizedDescription)") }
    cal = c
    calendarCreated = true
}
guard let target = cal else { fail("calendar missing") }
if !target.allowsContentModifications { fail("calendar '\(req.calendar)' is read-only") }

let cut = Calendar.current
func dayStart(_ s: String) -> Date? {
    let p = s.split(separator: "-").compactMap { Int($0) }
    guard p.count == 3 else { return nil }
    return cut.date(from: DateComponents(year: p[0], month: p[1], day: p[2]))
}

// 1. delete our own events in the window (only this calendar, only marked)
let from = Date(timeIntervalSince1970: req.window_start), to = Date(timeIntervalSince1970: req.window_end)
let pred = store.predicateForEvents(withStart: from, end: to, calendars: [target])
var deleted = 0
for ev in store.events(matching: pred) {
    guard ev.calendar.calendarIdentifier == target.calendarIdentifier, (ev.notes ?? "").contains(req.marker) else { continue }
    do { try store.remove(ev, span: .thisEvent, commit: false); deleted += 1 } catch { fail("delete failed: \(error.localizedDescription)") }
}

// 2. create the new ones
var created = 0
for e in req.events {
    let ev = EKEvent(eventStore: store)
    ev.calendar = target
    ev.title = e.title
    ev.isAllDay = e.allDay
    if e.allDay {
        guard let s = e.startDay.flatMap(dayStart), let l = e.endDay.flatMap(dayStart) else { fail("bad all-day dates for '\(e.title)'") }
        ev.startDate = s
        ev.endDate = cut.date(byAdding: DateComponents(day: 1, second: -1), to: l) ?? l
    } else {
        guard let s = e.start, let t = e.end else { fail("bad times for '\(e.title)'") }
        ev.startDate = Date(timeIntervalSince1970: s)
        ev.endDate = Date(timeIntervalSince1970: t)
    }
    if !e.location.isEmpty { ev.location = e.location }
    ev.notes = e.notes
    switch e.busy {
    case "Free": ev.availability = .free
    case "Tentative": ev.availability = .tentative
    case "OutOfOffice": ev.availability = .unavailable
    default: ev.availability = .busy
    }
    do { try store.save(ev, span: .thisEvent, commit: false); created += 1 } catch { fail("save failed: \(error.localizedDescription)") }
}
do { try store.commit() } catch { store.reset(); fail("commit failed: \(error.localizedDescription)") }
finish(["ok": true, "created": created, "deleted": deleted, "calendar_created": calendarCreated])
