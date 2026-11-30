"""Signed-in app: dashboards, schedule, sessions, messages, learners, library, hours."""
from collections import defaultdict
from datetime import datetime, time, timedelta

from flask import Response, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from flask_wtf.csrf import generate_csrf

from ..models import db
from . import bp
from .catalog import DAYS, HOURS, SKILLS, SKILL_LABELS, TRACKS
from .forms import (AssignForm, AvailabilityForm, FeedbackForm, HourForm, LessonForm, MessageForm,
                    ReportForm, SessionForm, StudyImportForm)
from . import explorer as lexplorer
from . import lichess
from .models import (Assignment, HourEntry, Lesson, LessonGame, LessonProgress, LessonSet, LessonSetItem, Message,
                     Pairing, Session as CSession, SetAssignment, SkillAssessment, User, chapter_done, log_event)
from .util import (bars_svg, fmt_dt, local_now, local_to_utc, radar_svg, ring_svg, roles_required,
                   to_local)


# ================================================================ helpers ===
def _active_pairings(user):
    q = Pairing.query.filter_by(status="active")
    if user.is_admin:
        return q.order_by(Pairing.created_at.desc()).all()
    if user.is_coach:
        return q.filter_by(coach_id=user.id).order_by(Pairing.created_at).all()
    return q.filter_by(learner_id=user.id).all()


def _pairing_or_404(pairing_id):
    p = db.session.get(Pairing, pairing_id) or abort(404)
    if not p.involves(current_user):
        abort(404)
    return p


def _session_or_404(session_id):
    s = db.session.get(CSession, session_id) or abort(404)
    if not s.pairing.involves(current_user):
        abort(404)
    return s


def _user_sessions_query(user):
    q = CSession.query.join(Pairing)
    if user.is_admin:
        return q
    if user.is_coach:
        return q.filter(Pairing.coach_id == user.id)
    return q.filter(Pairing.learner_id == user.id)


def skill_snapshot(learner_id, before=None):
    q = SkillAssessment.query.filter_by(learner_id=learner_id)
    if before:
        q = q.filter(SkillAssessment.created_at <= before)
    snap = {}
    for a in q.order_by(SkillAssessment.created_at).all():
        snap[a.skill] = a.level
    return snap


def _week_start_local(offset=0):
    now = local_now()
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday + timedelta(weeks=offset)


def _weekly_minutes(entries, weeks=8):
    """Bucket hour entries into the last N local weeks."""
    start = _week_start_local(-(weeks - 1)).date()
    buckets = [0] * weeks
    for e in entries:
        idx = (e.worked_on - start).days // 7
        if 0 <= idx < weeks:
            buckets[idx] += e.minutes
    labels = [(start + timedelta(weeks=i)).strftime("%-m/%-d") for i in range(weeks)]
    return buckets, labels


def _unread_by_pairing(user, pairing_ids):
    if not pairing_ids:
        return {}
    rows = (db.session.query(Message.pairing_id, db.func.count(Message.id))
            .filter(Message.pairing_id.in_(pairing_ids), Message.sender_id != user.id,
                    Message.read_at.is_(None))
            .group_by(Message.pairing_id).all())
    return dict(rows)


# ============================================================= dashboards ===
@bp.route("/app")
@login_required
def app_home():
    if current_user.is_admin:
        return redirect(url_for("coaching.admin_overview"))
    if current_user.is_coach:
        return _coach_dashboard()
    return _learner_dashboard()


def _learner_dashboard():
    profile = current_user.learner
    if profile is None:
        abort(404)
    pairing = profile.active_pairing()
    ctx = {"profile": profile, "pairing": pairing}

    if not pairing:
        from .models import LearnerProfile

        ahead = LearnerProfile.query.filter(LearnerProfile.status == "waiting",
                                            LearnerProfile.created_at < profile.created_at).count()
        ctx["queue_position"] = ahead + 1
        return render_template("coaching/learner_dashboard.html", **ctx)

    completed = pairing.completed_sessions
    now_snap = skill_snapshot(current_user.id)
    prev_snap = skill_snapshot(current_user.id, before=datetime.utcnow() - timedelta(days=30))
    ctx.update(
        next_session=pairing.next_session(),
        upcoming=[s for s in pairing.sessions if s.is_upcoming][:4],
        homework=[a for a in pairing.homework_items if not a.completed_at],
        done_homework=[a for a in pairing.homework_items if a.completed_at][-5:],
        reports=list(reversed(completed))[:3],
        need_feedback=[s for s in completed if not s.learner_rating][-2:],
        total_sessions=len(completed),
        total_minutes=sum(s.duration_min or 0 for s in completed),
        radar=radar_svg(SKILLS, now_snap, previous=prev_snap if prev_snap != now_snap else None),
        has_skills=bool(now_snap),
        unread=_unread_by_pairing(current_user, [pairing.id]).get(pairing.id, 0),
    )
    return render_template("coaching/learner_dashboard.html", **ctx)


def _coach_dashboard():
    profile = current_user.coach
    if profile is None:
        abort(404)
    if profile.status != "approved":
        return render_template("coaching/coach_pending.html", profile=profile)

    pairings = _active_pairings(current_user)
    now = datetime.utcnow()
    sessions = _user_sessions_query(current_user).filter(CSession.status == "scheduled").order_by(CSession.starts_at).all()
    upcoming = [s for s in sessions if s.starts_at >= now - timedelta(minutes=30)][:6]
    overdue = [s for s in sessions if s.needs_report]

    entries = current_user.hour_entries
    verified = sum(e.minutes for e in entries if e.status == "verified")
    pending = sum(e.minutes for e in entries if e.status == "pending")
    goal_min = (profile.hours_goal or 40) * 60
    weekly, labels = _weekly_minutes([e for e in entries if e.status != "rejected"])

    unread = _unread_by_pairing(current_user, [p.id for p in pairings])
    roster = []
    attention = []
    for s in overdue:
        attention.append({"kind": "report", "text": f"File report for {s.pairing.learner.name}",
                          "meta": fmt_dt(s.starts_at, "short"), "href": url_for("coaching.session_detail", session_id=s.id)})
    for p in pairings:
        nxt = p.next_session()
        snap = skill_snapshot(p.learner_id)
        roster.append({"p": p, "next": nxt, "done": len(p.completed_sessions),
                       "avg": round(sum(snap.values()) / len(snap), 1) if snap else None,
                       "unread": unread.get(p.id, 0),
                       "open_hw": sum(1 for a in p.homework_items if not a.completed_at)})
        if not nxt:
            attention.append({"kind": "schedule", "text": f"No session booked with {p.learner.name}",
                              "meta": "", "href": url_for("coaching.session_new", pairing=p.id)})
        if unread.get(p.id):
            attention.append({"kind": "message", "text": f"{unread[p.id]} unread from {p.learner.name}",
                              "meta": "", "href": url_for("coaching.thread", pairing_id=p.id)})
        if not snap and p.completed_sessions:
            attention.append({"kind": "assess", "text": f"Add a skill assessment for {p.learner.name}",
                              "meta": "", "href": url_for("coaching.learner_file", user_id=p.learner_id)})

    month_start = local_now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_sessions = _user_sessions_query(current_user).filter(
        CSession.status == "completed",
        CSession.starts_at >= local_to_utc(month_start.replace(tzinfo=None))).count()

    return render_template(
        "coaching/coach_dashboard.html",
        profile=profile, roster=roster, upcoming=upcoming, attention=attention,
        verified=verified, pending=pending, goal_min=goal_min,
        ring=ring_svg(verified / goal_min if goal_min else 0),
        bars=bars_svg([round(m / 60, 1) for m in weekly], labels, unit="h"),
        month_sessions=month_sessions,
    )


# =============================================================== schedule ===
@bp.route("/app/schedule")
@login_required
def schedule():
    offset = request.args.get("w", 0, type=int)
    start_local = _week_start_local(offset)
    end_local = start_local + timedelta(days=7)
    start_utc = local_to_utc(start_local.replace(tzinfo=None))
    end_utc = local_to_utc(end_local.replace(tzinfo=None))

    sessions = (_user_sessions_query(current_user)
                .filter(CSession.starts_at >= start_utc, CSession.starts_at < end_utc)
                .order_by(CSession.starts_at).all())
    first_hour, last_hour = HOURS[0], HOURS[-1] + 1
    blocks = []
    for s in sessions:
        loc = to_local(s.starts_at)
        mins_from_top = (loc.hour - first_hour) * 60 + loc.minute
        if loc.hour < first_hour or loc.hour >= last_hour:
            mins_from_top = max(0, min(mins_from_top, (last_hour - first_hour) * 60 - 30))
        other = s.pairing.learner if (current_user.is_coach or current_user.is_admin) else s.pairing.coach
        blocks.append({"s": s, "day": loc.weekday(), "top": mins_from_top,
                       "height": s.duration_min or 60, "who": other.name,
                       "label": fmt_dt(s.starts_at, "time"),
                       "coach": s.pairing.coach.name})

    profile = current_user.coach or current_user.learner
    avail = set(profile.availability or []) if profile else set()
    today_idx = local_now().weekday() if offset == 0 else None
    days = [(DAYS[i], (start_local + timedelta(days=i)).day, (start_local + timedelta(days=i)).date().isoformat())
            for i in range(7)]
    now_line = None
    if offset == 0:
        n = local_now()
        if first_hour <= n.hour < last_hour:
            now_line = (n.hour - first_hour) * 60 + n.minute
    return render_template("coaching/schedule.html", blocks=blocks, days=days, hours=HOURS, avail=avail,
                           offset=offset, today_idx=today_idx, now_line=now_line,
                           range_label=f"{start_local.strftime('%b %-d')} - {(end_local - timedelta(days=1)).strftime('%b %-d, %Y')}",
                           can_schedule=current_user.is_coach or current_user.is_admin)


@bp.route("/app/calendar.ics")
@login_required
def calendar_ics():
    since = datetime.utcnow() - timedelta(days=14)
    sessions = (_user_sessions_query(current_user).filter(CSession.starts_at >= since,
                                                          CSession.status == "scheduled").all())
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//EBCS//Coaching//EN", "CALSCALE:GREGORIAN",
             "X-WR-CALNAME:EBCS Coaching"]
    for s in sessions:
        other = s.pairing.other(current_user) if not current_user.is_admin else s.pairing.learner
        lines += ["BEGIN:VEVENT", f"UID:ebcs-session-{s.id}@ebcs", f"DTSTAMP:{stamp}",
                  f"DTSTART:{s.starts_at.strftime('%Y%m%dT%H%M%SZ')}",
                  f"DTEND:{s.ends_at.strftime('%Y%m%dT%H%M%SZ')}",
                  f"SUMMARY:Chess coaching with {other.name}",
                  f"LOCATION:{(s.location or '').replace(',', ' ')}", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return Response("\r\n".join(lines), mimetype="text/calendar",
                    headers={"Content-Disposition": "attachment; filename=ebcs-coaching.ics"})


# =============================================================== sessions ===
@bp.route("/app/sessions/new", methods=["GET", "POST"])
@roles_required("coach")
def session_new():
    pairings = _active_pairings(current_user)
    if not pairings:
        flash("You need an active learner before scheduling.", "error")
        return redirect(url_for("coaching.app_home"))
    form = SessionForm()
    form.pairing.choices = [(p.id, f"{p.learner.name}" + (f"  (coach: {p.coach.name})" if current_user.is_admin else ""))
                            for p in pairings]
    if request.method == "GET":
        pid = request.args.get("pairing", type=int)
        if pid in [p.id for p in pairings]:
            form.pairing.data = pid
        d = request.args.get("date")
        if d:
            try:
                form.date.data = datetime.strptime(d, "%Y-%m-%d").date()
            except ValueError:
                pass
        h = request.args.get("hour", type=int)
        if h is not None:
            form.time.data = time(h, 0)

    if form.validate_on_submit():
        pairing = next((p for p in pairings if p.id == form.pairing.data), None) or abort(400)
        start = local_to_utc(datetime.combine(form.date.data, form.time.data))
        dur = int(form.duration.data)
        repeats = int(form.repeat.data or 0) or 1
        created, clashes = [], []
        for i in range(repeats):
            st = start + timedelta(weeks=i)
            en = st + timedelta(minutes=dur)
            clash = (CSession.query.join(Pairing)
                     .filter(Pairing.coach_id == pairing.coach_id, CSession.status == "scheduled",
                             CSession.starts_at < en,
                             CSession.starts_at > st - timedelta(minutes=240)).all())
            if any(c.ends_at > st for c in clash):
                clashes.append(fmt_dt(st, "short"))
                continue
            s = CSession(pairing=pairing, starts_at=st, duration_min=dur, format="online",
                         location=form.location.data, agenda=form.agenda.data)
            db.session.add(s)
            created.append(s)
        if created:
            log_event(current_user, "scheduled", f"{len(created)} session(s) with {pairing.learner.name}")
            db.session.commit()
            msg = f"Scheduled {len(created)} session{'s' if len(created) > 1 else ''}."
            if clashes:
                msg += f" Skipped {len(clashes)} that clashed: {', '.join(clashes)}."
            flash(msg, "success")
            return redirect(url_for("coaching.schedule"))
        form.time.errors.append("That time clashes with a session you already have.")
    return render_template("coaching/session_new.html", form=form, pairings=pairings)


@bp.route("/app/sessions/<int:session_id>", methods=["GET", "POST"])
@login_required
def session_detail(session_id):
    s = _session_or_404(session_id)
    p = s.pairing
    is_coach = current_user.id == p.coach_id or current_user.is_admin
    is_learner = current_user.id == p.learner_id
    report_form = feedback_form = None

    if is_coach and s.status == "scheduled" and s.starts_at <= datetime.utcnow() + timedelta(minutes=15):
        report_form = ReportForm(prefix="r")
        if request.method == "GET":
            report_form.minutes.data = s.duration_min
        if report_form.submit.data and report_form.validate_on_submit():
            s.status = report_form.outcome.data
            s.reported_at = datetime.utcnow()
            if s.status == "completed":
                s.topics = report_form.topics.data
                s.summary = report_form.summary.data
                s.homework = report_form.homework.data
                if report_form.minutes.data:
                    s.duration_min = report_form.minutes.data
                if not HourEntry.query.filter_by(session_id=s.id).first():
                    db.session.add(HourEntry(coach_id=p.coach_id, session_id=s.id, kind="session",
                                             worked_on=to_local(s.starts_at).date(), minutes=s.duration_min,
                                             description=f"Session with {p.learner.name}"))
            log_event(current_user, f"reported session ({s.status})", p.learner.name)
            db.session.commit()
            flash("Report filed." + (" Your hours have been logged." if s.status == "completed" else ""), "success")
            return redirect(url_for("coaching.session_detail", session_id=s.id))

    if is_learner and s.status == "completed" and not s.learner_rating:
        feedback_form = FeedbackForm(prefix="f")
        if feedback_form.submit.data and feedback_form.validate_on_submit():
            s.learner_rating = int(feedback_form.rating.data)
            s.learner_feedback = feedback_form.feedback.data
            log_event(current_user, "left feedback", f"{s.learner_rating}/5 for {p.coach.name}")
            db.session.commit()
            flash("Thanks. Your coach sees your rating; comments go to EBCS staff too.", "success")
            return redirect(url_for("coaching.session_detail", session_id=s.id))

    return render_template("coaching/session_detail.html", s=s, p=p, is_coach=is_coach, is_learner=is_learner,
                           report_form=report_form, feedback_form=feedback_form, skill_labels=SKILL_LABELS)


@bp.route("/app/sessions/<int:session_id>/link", methods=["POST"])
@login_required
def session_link(session_id):
    """Coach (or admin) sets/changes the meeting link, optionally for every
    upcoming session with the same learner."""
    s = _session_or_404(session_id)
    p = s.pairing
    if current_user.id != p.coach_id and not current_user.is_admin:
        abort(403)
    link = (request.form.get("location") or "").strip()[:240] or None
    targets = [s]
    if request.form.get("apply_all"):
        now = datetime.utcnow()
        targets += [x for x in p.sessions
                    if x.id != s.id and x.status == "scheduled" and x.starts_at >= now]
    for x in targets:
        x.location = link
    log_event(current_user, "updated meeting link", f"{p.learner.name} ({len(targets)} session(s))")
    db.session.commit()
    flash("Meeting link updated.", "success")
    return redirect(url_for("coaching.session_detail", session_id=s.id))


@bp.route("/app/sessions/<int:session_id>/cancel", methods=["POST"])
@login_required
def session_cancel(session_id):
    s = _session_or_404(session_id)
    if s.status != "scheduled":
        abort(400)
    s.status = "cancelled"
    s.summary = (request.form.get("reason") or "").strip()[:300] or None
    log_event(current_user, "cancelled session", f"{s.pairing.learner.name}, {fmt_dt(s.starts_at, 'short')}")
    db.session.commit()
    flash("Session cancelled.", "success")
    return redirect(url_for("coaching.schedule"))


# =============================================================== messages ===
@bp.route("/app/messages")
@login_required
def inbox():
    if current_user.is_admin:
        return redirect(url_for("coaching.admin_messages"))
    q = Pairing.query.filter((Pairing.coach_id == current_user.id) | (Pairing.learner_id == current_user.id))
    pairings = q.order_by(Pairing.status, Pairing.created_at.desc()).all()
    if len(pairings) == 1:
        return redirect(url_for("coaching.thread", pairing_id=pairings[0].id))
    unread = _unread_by_pairing(current_user, [p.id for p in pairings])
    threads = [{"p": p, "other": p.other(current_user), "last": p.messages[-1] if p.messages else None,
                "unread": unread.get(p.id, 0)} for p in pairings]
    threads.sort(key=lambda t: t["last"].created_at if t["last"] else t["p"].created_at, reverse=True)
    return render_template("coaching/inbox.html", threads=threads)


@bp.route("/app/messages/<int:pairing_id>", methods=["GET", "POST"])
@login_required
def thread(pairing_id):
    p = _pairing_or_404(pairing_id)
    form = MessageForm()
    if form.validate_on_submit():
        if p.status != "active":
            flash("This pairing has ended, so the thread is read-only.", "error")
        else:
            db.session.add(Message(pairing=p, sender_id=current_user.id, body=form.body.data.strip()))
            db.session.commit()
            return redirect(url_for("coaching.thread", pairing_id=p.id) + "#end")
    now = datetime.utcnow()
    changed = False
    for m in p.messages:
        if m.sender_id != current_user.id and not m.read_at and not current_user.is_admin:
            m.read_at = now
            changed = True
    if changed:
        db.session.commit()
    other = p.learner if current_user.is_admin else p.other(current_user)
    return render_template("coaching/thread.html", p=p, form=form, other=other)


@bp.route("/app/messages/flag/<int:message_id>", methods=["POST"])
@login_required
def message_flag(message_id):
    m = db.session.get(Message, message_id) or abort(404)
    if not m.pairing.involves(current_user):
        abort(404)
    m.flagged = True
    m.flag_reason = (request.form.get("reason") or "Reported by participant")[:200]
    log_event(current_user, "reported a message", f"thread #{m.pairing_id}")
    db.session.commit()
    flash("Reported. EBCS staff will review it. You can also email eastbaychesssociety@gmail.com.", "success")
    return redirect(url_for("coaching.thread", pairing_id=m.pairing_id))


# ========================================================== learner file ===
def _coach_pairing_for(learner_id):
    q = Pairing.query.filter_by(learner_id=learner_id, status="active")
    if not current_user.is_admin:
        q = q.filter_by(coach_id=current_user.id)
    return q.first()


@bp.route("/app/learners/<int:user_id>")
@roles_required("coach")
def learner_file(user_id):
    learner = db.session.get(User, user_id) or abort(404)
    pairing = _coach_pairing_for(user_id)
    if not pairing and not current_user.is_admin:
        abort(404)
    if not learner.learner:
        abort(404)
    now_snap = skill_snapshot(user_id)
    prev_snap = skill_snapshot(user_id, before=datetime.utcnow() - timedelta(days=30))
    history = (SkillAssessment.query.filter_by(learner_id=user_id)
               .order_by(SkillAssessment.created_at.desc()).limit(30).all())
    assign_form = AssignForm()
    assign_form.lesson.choices = _assign_choices()
    sessions = sorted([s for pr in learner.learner_pairings for s in pr.sessions],
                      key=lambda s: s.starts_at, reverse=True)
    game_progress = {}
    if pairing:
        for a in pairing.assignments:
            g = a.lesson.game
            if g and g.turns and a.lesson_id not in game_progress:
                prog = LessonProgress.query.filter_by(lesson_id=a.lesson_id, user_id=user_id).first()
                got = len(set(prog.found_list) & set(g.turns)) if prog else 0
                game_progress[a.lesson_id] = (got, len(g.turns))
    return render_template("coaching/learner_file.html", learner=learner, profile=learner.learner, pairing=pairing,
                           game_progress=game_progress,
                           snap=now_snap, radar=radar_svg(SKILLS, now_snap, previous=prev_snap or None),
                           history=history, assign_form=assign_form, sessions=sessions,
                           skill_labels=SKILL_LABELS)


@bp.route("/app/learners/<int:user_id>/assess", methods=["POST"])
@roles_required("coach")
def learner_assess(user_id):
    pairing = _coach_pairing_for(user_id)
    if not pairing:
        abort(404)
    current = skill_snapshot(user_id)
    changed = 0
    for key, _ in SKILLS:
        val = request.form.get(f"skill_{key}", type=int)
        if val is None or not 0 <= val <= 5:
            continue
        if current.get(key) != val:
            db.session.add(SkillAssessment(learner_id=user_id, assessed_by_id=current_user.id, skill=key,
                                           level=val, note=(request.form.get("note") or "")[:240] or None))
            changed += 1
    if changed:
        log_event(current_user, "updated skills", f"{pairing.learner.name} ({changed})")
        db.session.commit()
        flash(f"Saved {changed} skill change{'s' if changed > 1 else ''}.", "success")
    else:
        flash("No changes.", "info")
    return redirect(url_for("coaching.learner_file", user_id=user_id))


@bp.route("/app/pairings/<int:pairing_id>/assign", methods=["POST"])
@roles_required("coach")
def assign_lesson(pairing_id):
    p = _pairing_or_404(pairing_id)
    if p.coach_id != current_user.id and not current_user.is_admin:
        abort(403)
    form = AssignForm()
    form.lesson.choices = _assign_choices()
    if form.validate_on_submit():
        if form.lesson.data < 0:  # a whole study (negative id = set id)
            db.session.add(SetAssignment(pairing=p, set_id=-form.lesson.data, due_on=form.due_on.data,
                                         note=form.note.data))
        else:
            db.session.add(Assignment(pairing=p, lesson_id=form.lesson.data, due_on=form.due_on.data,
                                      note=form.note.data))
        log_event(current_user, "assigned lesson", p.learner.name)
        db.session.commit()
        flash("Lesson assigned.", "success")
    else:
        flash("Couldn't assign that lesson.", "error")
    return redirect(url_for("coaching.learner_file", user_id=p.learner_id))


def _assign_choices():
    """Published studies (as one item, negative id) then published lessons that aren't in a study."""
    in_sets = {i.lesson_id for i in LessonSetItem.query.all()}
    out = [(-st.id, f"{st.title} ({len(st.items)} chapters)")
           for st in LessonSet.query.filter_by(published=True).order_by(LessonSet.title).all() if st.items]
    out += [(l.id, l.title) for l in Lesson.query.filter_by(published=True).order_by(Lesson.track, Lesson.level).all()
            if l.id not in in_sets]
    return out


@bp.route("/app/set-assignments/<int:assignment_id>/toggle", methods=["POST"])
@login_required
def set_assignment_toggle(assignment_id):
    a = db.session.get(SetAssignment, assignment_id) or abort(404)
    if not a.pairing.involves(current_user):
        abort(404)
    a.completed_at = None if a.completed_at else datetime.utcnow()
    db.session.commit()
    return redirect(request.referrer or url_for("coaching.app_home"))


@bp.route("/app/assignments/<int:assignment_id>/toggle", methods=["POST"])
@login_required
def assignment_toggle(assignment_id):
    a = db.session.get(Assignment, assignment_id) or abort(404)
    if not a.pairing.involves(current_user):
        abort(404)
    a.completed_at = None if a.completed_at else datetime.utcnow()
    db.session.commit()
    return redirect(request.referrer or url_for("coaching.app_home"))


# ================================================================ library ===
def _staff():
    return current_user.is_coach or current_user.is_admin


def _can_manage(obj):
    return current_user.is_admin or obj.created_by_id == current_user.id


def _assigned_set_ids(user):
    return {sa.set_id for p in user.learner_pairings for sa in (p.set_assignments or [])}


def _assigned_ids(user):
    """Lessons a learner may open: assigned directly, or a chapter of an assigned study."""
    ids = {a.lesson_id for p in user.learner_pairings for a in p.assignments}
    for p in user.learner_pairings:
        for sa in p.set_assignments or []:
            ids.update(i.lesson_id for i in sa.set.items)
    return ids


@bp.route("/app/library")
@login_required
def library():
    track = request.args.get("track")
    staff = _staff()
    q = Lesson.query
    if not staff:
        q = q.filter_by(published=True)
    if current_user.is_learner:  # learners only see their own homework
        q = q.filter(Lesson.id.in_(_assigned_ids(current_user) or [0]))
    if track:
        q = q.filter_by(track=track)
    in_sets = {i.lesson_id for i in LessonSetItem.query.all()}
    lessons = [l for l in q.order_by(Lesson.level, Lesson.title).all() if l.id not in in_sets]
    sq = LessonSet.query
    if not staff:
        sq = sq.filter_by(published=True)
    if current_user.is_learner:
        sq = sq.filter(LessonSet.id.in_(_assigned_set_ids(current_user) or [0]))
    sets = [st for st in sq.order_by(LessonSet.title).all() if st.first and (not track or st.first.track == track)]
    grouped = defaultdict(list)
    for st in sets:
        grouped[st.first.track].append(st)
    for l in lessons:
        grouped[l.track].append(l)
    assigned, set_assigned = {}, {}
    if current_user.is_learner:
        for p in current_user.learner_pairings:
            for a in p.assignments:
                assigned[a.lesson_id] = a
            for sa in p.set_assignments or []:
                set_assigned[sa.set_id] = sa
    return render_template("coaching/library.html", grouped=grouped, tracks=TRACKS, track=track,
                           assigned=assigned, set_assigned=set_assigned, count=len(lessons) + len(sets),
                           can_manage=_can_manage if staff else (lambda o: False))


@bp.route("/app/library/set/<int:set_id>")
@login_required
def lesson_set(set_id):
    st = db.session.get(LessonSet, set_id) or abort(404)
    staff = _staff()
    if not staff and (not st.published or (current_user.is_learner and st.id not in _assigned_set_ids(current_user))):
        abort(404)
    chapters = [l for l in st.lessons if staff or l.published]
    ids = [l.id for l in chapters] or [0]
    turns_by = {g.lesson_id: g.turns for g in LessonGame.query.filter(LessonGame.lesson_id.in_(ids))}  # one query
    progress = {}
    if current_user.is_learner:
        progs = {p.lesson_id: p for p in LessonProgress.query.filter(
            LessonProgress.user_id == current_user.id, LessonProgress.lesson_id.in_(ids))}
        for l in chapters:
            pr = progs.get(l.id)
            turns = turns_by.get(l.id, [])
            progress[l.id] = {"done": chapter_done(l, pr, turns),
                              "found": len(set(pr.found_list) & set(turns)) if pr else 0, "total": len(turns)}
    done = sum(1 for v in progress.values() if v["done"])
    return render_template("coaching/lesson_set.html", st=st, chapters=chapters, progress=progress, done=done,
                           manage=staff and _can_manage(st))


def _manage_set_or_403(set_id):
    st = db.session.get(LessonSet, set_id) or abort(404)
    if not _staff() or not _can_manage(st):
        abort(403)
    return st


@bp.route("/app/library/set/<int:set_id>/publish", methods=["POST"])
@roles_required("coach")
def lesson_set_publish(set_id):
    st = _manage_set_or_403(set_id)
    on = request.form.get("on") == "1"
    st.published = on
    for l in st.lessons:
        l.published = on
    db.session.commit()
    return redirect(url_for("coaching.lesson_set", set_id=st.id))


_TRACK_LABELS = dict(TRACKS)


@bp.route("/app/library/set/<int:set_id>/track", methods=["POST"])
@roles_required("coach")
def lesson_set_track(set_id):
    st = _manage_set_or_403(set_id)
    track = request.form.get("track")
    if track in _TRACK_LABELS:
        for l in st.lessons:
            l.track = track
        db.session.commit()
        flash(f"Moved to {_TRACK_LABELS[track]}.", "success")
    return redirect(url_for("coaching.lesson_set", set_id=st.id))


@bp.route("/app/library/move", methods=["POST"])
@roles_required("coach")
def library_move():
    track = request.form.get("track")
    if track not in _TRACK_LABELS:
        abort(400)
    n = 0
    for sid in request.form.getlist("set", type=int):
        st = db.session.get(LessonSet, sid)
        if st and _can_manage(st):
            for l in st.lessons:
                l.track = track
            n += 1
    for lid in request.form.getlist("lesson", type=int):
        l = db.session.get(Lesson, lid)
        if l and _can_manage(l):
            l.track = track
            n += 1
    db.session.commit()
    flash(f'{n} lesson{"" if n == 1 else "s"} moved to {_TRACK_LABELS[track]}.', "success")
    return redirect(request.referrer or url_for("coaching.library"))


@bp.route("/app/library/set/<int:set_id>/puzzle", methods=["POST"])
@roles_required("coach")
def lesson_set_puzzle(set_id):
    st = _manage_set_or_403(set_id)
    for l in st.lessons:
        if l.game:
            l.game.set_turns(lichess.bottom_side_turns(l.game.pgn, l.game.orientation))
    db.session.commit()
    return redirect(url_for("coaching.lesson_set", set_id=st.id))


def _delete_lessons(lessons):
    """Delete lessons plus their homework entries, progress, game and study membership."""
    ids = [l.id for l in lessons]
    if not ids:
        return
    Assignment.query.filter(Assignment.lesson_id.in_(ids)).delete(synchronize_session=False)
    LessonProgress.query.filter(LessonProgress.lesson_id.in_(ids)).delete(synchronize_session=False)
    LessonGame.query.filter(LessonGame.lesson_id.in_(ids)).delete(synchronize_session=False)
    LessonSetItem.query.filter(LessonSetItem.lesson_id.in_(ids)).delete(synchronize_session=False)
    Lesson.query.filter(Lesson.id.in_(ids)).delete(synchronize_session=False)
    db.session.flush()
    db.session.expire_all()
    for st in LessonSet.query.all():  # a study with no chapters left goes too
        if not st.items:
            _delete_set_row(st)


def _delete_set_row(st):
    SetAssignment.query.filter_by(set_id=st.id).delete(synchronize_session=False)
    LessonSetItem.query.filter_by(set_id=st.id).delete(synchronize_session=False)
    LessonSet.query.filter_by(id=st.id).delete(synchronize_session=False)
    db.session.flush()


def _delete_set(st):
    ids = [l.id for l in st.lessons]
    _delete_set_row(st)
    db.session.expire_all()
    _delete_lessons(Lesson.query.filter(Lesson.id.in_(ids or [0])).all())


@bp.route("/app/library/set/<int:set_id>/delete", methods=["POST"])
@roles_required("coach")
def lesson_set_delete(set_id):
    st = _manage_set_or_403(set_id)
    title = st.title
    _delete_set(st)
    log_event(current_user, "deleted study", title[:80])
    db.session.commit()
    flash("Study deleted.", "success")
    return redirect(url_for("coaching.library"))


@bp.route("/app/library/<slug>/delete", methods=["POST"])
@roles_required("coach")
def lesson_delete(slug):
    l = Lesson.query.filter_by(slug=slug).first_or_404()
    if not _can_manage(l):
        abort(403)
    set_id = l.set_item.set_id if l.set_item else None
    log_event(current_user, "deleted lesson", l.title[:80])
    _delete_lessons([l])
    db.session.commit()
    flash("Lesson deleted.", "success")
    if set_id and db.session.get(LessonSet, set_id):
        return redirect(url_for("coaching.lesson_set", set_id=set_id))
    return redirect(url_for("coaching.library"))


@bp.route("/app/library/delete", methods=["POST"])
@roles_required("coach")
def library_delete():
    n = 0
    for sid in request.form.getlist("set", type=int):
        st = db.session.get(LessonSet, sid)
        if st and _can_manage(st):
            _delete_set(st)
            n += 1
    for lid in request.form.getlist("lesson", type=int):
        l = db.session.get(Lesson, lid)
        if l and _can_manage(l):
            _delete_lessons([l])
            n += 1
    if n:
        log_event(current_user, "deleted lessons", str(n))
    db.session.commit()
    flash(f'{n} lesson{"" if n == 1 else "s"} deleted.', "success")
    return redirect(request.referrer or url_for("coaching.library"))


@bp.route("/app/explorer")
@login_required
def explorer_page():
    return render_template("coaching/explorer.html",
                           data_url=url_for("coaching.explorer_data"),
                           csrf=generate_csrf())


@bp.route("/app/explorer/data")
@login_required
def explorer_data():
    """Lichess data for signed-in users only. The token stays on the server."""
    kind = request.args.get("kind", "")
    try:
        if kind == "openings":
            return jsonify(lexplorer.openings(request.args.get("q", "")))
        return jsonify(lexplorer.position(kind, request.args.get("fen", ""),
                                          speeds=request.args.get("speeds", "blitz,rapid,classical"),
                                          ratings=request.args.get("ratings", "1600,1800,2000,2200,2500")))
    except lexplorer.Busy:
        return jsonify({"error": "busy"}), 429
    except lexplorer.Unavailable:
        return jsonify({"error": "unavailable"}), 503
    except ValueError:
        return jsonify({"error": "bad request"}), 400


@bp.route("/app/library/<slug>")
@login_required
def lesson(slug):
    l = Lesson.query.filter_by(slug=slug).first_or_404()
    staff = _staff()
    if not l.published and not staff:
        abort(404)
    if current_user.is_learner and l.id not in _assigned_ids(current_user):
        abort(404)
    assignment = None
    if current_user.is_learner:
        for p in current_user.learner_pairings:
            for a in p.assignments:
                if a.lesson_id == l.id and not a.completed_at:
                    assignment = a

    lset = l.set_item.set if l.set_item else None
    prev_l = next_l = None
    if lset:
        chain = [x for x in lset.lessons if staff or x.published]
        if l in chain:
            i = chain.index(l)
            prev_l = chain[i - 1] if i > 0 else None
            next_l = chain[i + 1] if i + 1 < len(chain) else None
        siblings = []
    else:
        siblings = Lesson.query.filter_by(track=l.track, published=True).order_by(Lesson.level, Lesson.title).all()
        if current_user.is_learner:
            mine = _assigned_ids(current_user)
            siblings = [x for x in siblings if x.id in mine]

    preview = bool(request.args.get("preview")) and staff and bool(l.game)
    game_cfg = None
    if l.game:
        found = []
        if current_user.is_learner:
            prog = LessonProgress.query.filter_by(lesson_id=l.id, user_id=current_user.id).first()
            if not prog:  # opening a chapter counts as progress when it has no puzzles
                prog = LessonProgress(lesson_id=l.id, user_id=current_user.id, found="[]")
                db.session.add(prog)
                db.session.commit()
            found = prog.found_list
        game_cfg = {
            "pgn": l.game.pgn,
            "orientation": l.game.orientation or "white",
            "turns": l.game.turns,
            "found": found,
            "canEdit": bool(_can_manage(l)) and not preview,
            "isLearner": bool(current_user.is_learner) or preview,
            "turnsUrl": url_for("coaching.lesson_turns", slug=l.slug),
            "foundUrl": "" if preview else url_for("coaching.lesson_found", slug=l.slug),
            "engineUrl": url_for("static", filename="coaching/engine/stockfish-18-lite-single.js"),
            "lichessUrl": url_for("coaching.explorer_data"),
            "csrf": generate_csrf(),
        }
    return render_template("coaching/lesson.html", l=l, assignment=assignment, siblings=siblings,
                           game_cfg=game_cfg, lset=lset, prev_l=prev_l, next_l=next_l, preview=preview,
                           manage=staff and _can_manage(l))


def _slugify(text):
    import re

    base = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:70] or "lesson"
    slug, n = base, 2
    while Lesson.query.filter_by(slug=slug).first():
        slug = f"{base}-{n}"
        n += 1
    return slug


@bp.route("/app/library/new", methods=["GET", "POST"])
@bp.route("/app/library/<slug>/edit", methods=["GET", "POST"])
@roles_required("coach")
def lesson_edit(slug=None):
    if current_user.is_coach and (not current_user.coach or current_user.coach.status != "approved"):
        abort(403)
    l = Lesson.query.filter_by(slug=slug).first_or_404() if slug else None
    if l and not current_user.is_admin and l.created_by_id != current_user.id:
        abort(403)
    form = LessonForm(obj=l)
    if request.method == "GET" and l:
        form.level.data = str(l.level)
    if form.validate_on_submit():
        if not l:
            l = Lesson(slug=_slugify(form.title.data), created_by_id=current_user.id)
            db.session.add(l)
        form.populate_obj(l)
        l.level = int(form.level.data)
        l.fen = (l.fen or "").strip() or None
        log_event(current_user, "saved lesson", l.title)
        db.session.commit()
        flash("Lesson saved.", "success")
        return redirect(url_for("coaching.lesson", slug=l.slug))
    return render_template("coaching/lesson_edit.html", form=form, l=l)


@bp.route("/app/library/import", methods=["GET", "POST"])
@roles_required("coach")
def lesson_import():
    """Turn every chapter of a public/unlisted Lichess study into a lesson, grouped as one study."""
    if current_user.is_coach and (not current_user.coach or current_user.coach.status != "approved"):
        abort(403)
    form = StudyImportForm()
    if form.validate_on_submit():
        sid = lichess.study_id(form.link.data)
        if not sid:
            form.link.errors.append("That doesn't look like a Lichess study link.")
            return render_template("coaching/lesson_import.html", form=form)
        try:
            chapters = lichess.split_chapters(lichess.fetch_study(sid))
        except lichess.Busy:
            flash("Lichess is busy right now. Try again in a minute.", "error")
            return render_template("coaching/lesson_import.html", form=form)
        except lichess.LoadFailed:
            chapters = []
        if not chapters:
            flash("Couldn't load that study. Make sure it's public or unlisted on Lichess.", "error")
            return render_template("coaching/lesson_import.html", form=form)

        study_name = chapters[0]["headers"].get("StudyName") or ""
        study_url = f"https://lichess.org/study/{sid}"
        st = LessonSet.query.filter_by(source_url=study_url).first()
        if not st:
            st = LessonSet(title=(study_name or study_url)[:200], source_url=study_url, published=False,
                           created_by_id=current_user.id)
            db.session.add(st)
            db.session.flush()
        pos = len(st.items)
        existing = {g.source_url for g in LessonGame.query.filter(LessonGame.source_url.like(study_url + "%")).all()}
        imported = 0
        for i, ch in enumerate(chapters, 1):
            h = ch["headers"]
            source = (h.get("ChapterURL") or f"{study_url}#{i}")[:300]
            if source in existing:
                continue  # already imported this chapter
            name = h.get("StudyName") or study_name
            title = (h.get("ChapterName") or f"{name} ({i})")[:160]
            l = Lesson(slug=_slugify(title), title=title, track=form.track.data, level=int(form.level.data),
                       minutes=15, summary=name[:300] or None, body=None,
                       fen=(h.get("FEN") or lichess.START_FEN)[:100], solution=None,
                       published=st.published, created_by_id=current_user.id)  # drafts until published
            db.session.add(l)
            db.session.flush()
            orient = "black" if (h.get("Orientation") or "white").lower() == "black" else "white"
            g = LessonGame(lesson_id=l.id, pgn=ch["pgn"], study_name=name[:200] or None, source_url=source,
                           orientation=orient, your_turn="[]")
            if form.auto_puzzle.data:
                g.set_turns(lichess.bottom_side_turns(ch["pgn"], orient))
            db.session.add(g)
            db.session.add(LessonSetItem(set_id=st.id, lesson_id=l.id, position=pos))
            pos += 1
            imported += 1
        log_event(current_user, "imported Lichess study", study_name[:80])
        db.session.commit()
        flash(f'Imported {imported} lesson{"" if imported == 1 else "s"} from "{study_name}".', "success")
        return redirect(url_for("coaching.lesson_set", set_id=st.id))
    return render_template("coaching/lesson_import.html", form=form)


def _json_body():
    data = request.get_json(silent=True) or {}
    try:
        return data, int(data.get("ply"))
    except (TypeError, ValueError):
        abort(400)


@bp.route("/app/library/<slug>/turns", methods=["POST"])
@roles_required("coach")
def lesson_turns(slug):
    """Coach marks or unmarks a "Your turn" move. Body: {"ply": n, "on": bool}."""
    l = Lesson.query.filter_by(slug=slug).first_or_404()
    if not l.game or not _can_manage(l):
        abort(403)
    data, ply = _json_body()
    if ply < 0 or ply > 1000:
        abort(400)
    turns = set(l.game.turns)
    if data.get("on"):
        turns.add(ply)
    else:
        turns.discard(ply)
    l.game.set_turns(turns)
    db.session.commit()
    return jsonify(turns=l.game.turns)


@bp.route("/app/library/<slug>/found", methods=["POST"])
@login_required
def lesson_found(slug):
    """A learner found a "Your turn" move. Body: {"ply": n}."""
    l = Lesson.query.filter_by(slug=slug).first_or_404()
    if not l.game or not current_user.is_learner or l.id not in _assigned_ids(current_user):
        abort(403)
    _, ply = _json_body()
    if ply not in l.game.turns:
        abort(400)
    prog = LessonProgress.query.filter_by(lesson_id=l.id, user_id=current_user.id).first()
    if not prog:
        prog = LessonProgress(lesson_id=l.id, user_id=current_user.id, found="[]")
        db.session.add(prog)
    prog.add(ply)
    db.session.commit()
    return jsonify(found=prog.found_list)


# ================================================================== hours ===
@bp.route("/app/hours", methods=["GET", "POST"])
@roles_required("coach")
def hours():
    form = HourForm()
    if request.method == "GET":
        form.worked_on.data = local_now().date()
    if form.validate_on_submit():
        db.session.add(HourEntry(coach_id=current_user.id, kind=form.kind.data, worked_on=form.worked_on.data,
                                 minutes=form.minutes.data, description=form.description.data))
        log_event(current_user, "logged hours", f"{form.minutes.data} min")
        db.session.commit()
        flash("Logged. EBCS staff will confirm it.", "success")
        return redirect(url_for("coaching.hours"))
    entries = sorted(current_user.hour_entries, key=lambda e: (e.worked_on, e.id), reverse=True)
    totals = defaultdict(int)
    for e in entries:
        totals[e.status] += e.minutes
    profile = current_user.coach
    goal = (profile.hours_goal if profile else 40) * 60
    return render_template("coaching/hours.html", form=form, entries=entries, totals=totals, goal=goal,
                           ring=ring_svg(totals["verified"] / goal if goal else 0, size=120, stroke=10))


@bp.route("/app/hours/statement")
@roles_required("coach")
def hours_statement():
    coach = current_user
    if current_user.is_admin and request.args.get("coach", type=int):
        coach = db.session.get(User, request.args.get("coach", type=int)) or abort(404)
    entries = sorted([e for e in coach.hour_entries if e.status == "verified"], key=lambda e: e.worked_on)
    by_month = defaultdict(int)
    for e in entries:
        by_month[e.worked_on.strftime("%B %Y")] += e.minutes
    total = sum(e.minutes for e in entries)
    return render_template("coaching/hours_statement.html", coach=coach, entries=entries, by_month=by_month,
                           total=total, issued=local_now())


# =============================================================== settings ===
@bp.route("/app/settings", methods=["GET", "POST"])
@login_required
def settings():
    profile = current_user.coach or current_user.learner
    form = AvailabilityForm(obj=profile) if profile else None
    if form and form.submit.data and form.validate_on_submit():
        profile.availability = form.availability.data
        if current_user.is_coach and request.form.get("bio") is not None:
            profile.bio = request.form.get("bio", "")[:600]
        db.session.commit()
        flash("Saved.", "success")
        return redirect(url_for("coaching.settings"))
    if request.method == "POST" and request.form.get("action") == "name" and current_user.is_admin:
        # admins only; coaches and learners email EBCS to change theirs
        name = (request.form.get("name") or "").strip()[:120]
        if name:
            current_user.name = name
            log_event(current_user, "changed name", name)
            db.session.commit()
            flash("Name updated.", "success")
        return redirect(url_for("coaching.settings"))
    if request.method == "POST" and request.form.get("action") == "password":
        # CSRF is already enforced app-wide by CSRFProtect.
        cur, new = request.form.get("current", ""), request.form.get("new", "")
        if not current_user.check_password(cur):
            flash("Current password is wrong.", "error")
        elif len(new) < 8:
            flash("New password needs at least 8 characters.", "error")
        else:
            current_user.set_password(new)
            db.session.commit()
            flash("Password updated.", "success")
        return redirect(url_for("coaching.settings"))
    return render_template("coaching/settings.html", form=form, profile=profile)
