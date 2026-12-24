import io
import json
import re
from datetime import datetime, time, timedelta
from html import unescape
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time as time_now
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote
from zoneinfo import ZoneInfo

from django.contrib.auth.models import Group
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from . import assistant, backup, colleges, ics, reports, scrum, totp
from .models import Activity, AuditLog, College, Config, Contact, Event, Freelancer, Invite, Lead, Notification, Organisation, Plan, Scrum, ScrumTask, Stage, User
from .reminders import send_emails, tick, working_days_between
from .services import DuplicateIndex, after_quiet_hours, money, rank_leads, respond, save_event, save_lead

IST = ZoneInfo("Asia/Kolkata")


def local(value):
    return timezone.localtime(value).strftime("%Y-%m-%dT%H:%M")


class Base(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("admin@example.com", password=None)
        self.director = self.person("Director")
        self.manager = self.person("Manager")
        self.employee = self.person("Employee", manager=self.manager)
        self.other = self.person("Employee", name="other")
        self.consultant = self.person("Consultant")
        self.trainer = self.person("Trainer")
        self.now = timezone.now()

    def person(self, *roles, name=None, **extra):
        user = User.objects.create_user(f"{name or roles[0].lower()}@example.com", password=None, first_name=name or roles[0], **extra)
        user.groups.set(Group.objects.filter(name__in=roles))
        return User.objects.get(pk=user.pk)

    def lead(self, owner=None, due=None, **extra):
        org = Organisation.objects.create(name=extra.pop("org", "Sunrise College"))
        return Lead.objects.create(
            organisation=org, contact=Contact.objects.create(organisation=org, name="Asha"), line="training", source="Referral",
            stage=Stage.objects.get(line="training", name=extra.pop("stage", "New")), owner=owner or self.employee,
            next_action="Call", next_due=due or self.now + timedelta(days=1), **extra,
        )

    def session(self, start=None, trainer=None, **extra):
        start = start or self.now + timedelta(days=3)
        trainer = trainer or self.trainer
        event = Event(kind="session", title="Seminar", organiser=self.employee, start=start, end=start + timedelta(hours=2), trainer=trainer, **extra)
        save_event(event, {trainer}, self.employee)
        return event

    def texts(self, user):
        return "\n".join(user.notifications.values_list("text", flat=True))


class LeadTests(Base):
    def new(self, **extra):
        return {
            "org_name": "Lakeview", "contact_name": "Dev", "contact_phone": "+91 98765 43210", "country": "India", "line": "training", "currency": "INR",
            "source": "Referral", "next_action": "Call", "next_due": local(self.now + timedelta(minutes=10)), **extra,
        }

    def test_postpone_counts_from_today_keeps_the_time_and_needs_edit_rights(self):
        lead = self.lead(due=self.now - timedelta(days=4))
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(f"/leads/{lead.pk}/postpone/", {"days": "1"}).status_code, 404)
        self.client.force_login(self.employee)
        self.assertEqual(self.client.post(f"/leads/{lead.pk}/postpone/", {"days": "999"}).status_code, 400)
        was = timezone.localtime(lead.next_due)
        self.client.post(f"/leads/{lead.pk}/postpone/", {"days": "3"})
        lead.refresh_from_db()
        now = timezone.localtime(lead.next_due)
        self.assertEqual((now.date(), now.time()), (timezone.localdate() + timedelta(days=3), was.time()))

    def test_saved_views_are_private_and_hold_only_known_filters(self):
        self.client.force_login(self.employee)
        reply = self.client.post("/leads/views/", {"name": "Training", "query": "show=open&line=training&next=http://evil&sort="})
        self.assertRedirects(reply, "/leads/?line=training")
        view = self.employee.views.get()
        self.assertContains(self.client.get("/leads/?line=training"), "Remove the view Training")
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get("/leads/"), "?line=training")
        self.assertEqual(self.client.post(f"/leads/views/{view.pk}/delete/").status_code, 404)

    def test_board_totals_convert_currencies_and_hide_from_consultants(self):
        self.lead(value=200000).shared_with.add(self.consultant)
        self.lead(value=1000, currency="USD", org="Gulf Co")
        self.client.force_login(self.employee)
        self.assertContains(self.client.get("/leads/?view=board&line=training"), "₹2 L + USD")
        Config.objects.update_or_create(pk=1, defaults={"usd_rate": 80})
        self.assertContains(self.client.get("/leads/?view=board&line=training"), "₹2.8 L")
        self.client.force_login(self.consultant)
        board = self.client.get("/leads/?view=board&line=training")
        self.assertContains(board, "Sunrise College")
        self.assertNotContains(board, "₹")

    def test_instant_search_shows_only_what_the_person_may_see(self):
        self.lead()
        self.client.force_login(self.employee)
        self.assertContains(self.client.get("/search/?quick=1&q=sunrise"), "Sunrise College")
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get("/search/?quick=1&q=sunrise"), "Sunrise College")

    def test_whatsapp_link_needs_a_country_code(self):
        org = Organisation(name="A", country="India")
        for phone, country, want in (("98765 43210", "India", "919876543210"), ("+971 50 123 4567", "UAE", "971501234567"), ("050 123 4567", "UAE", "")):
            org.country = country
            self.assertEqual(Contact(organisation=org, name="B", phone=phone).whatsapp, want)

    def test_new_lead_shows_in_my_day_and_is_reminded_on_time(self):
        self.client.force_login(self.employee)
        self.assertEqual(self.client.post("/leads/new/", self.new()).status_code, 302)
        lead = Lead.objects.get()
        self.assertEqual((lead.owner, lead.stage.name), (self.employee, "New"))
        self.assertContains(self.client.get("/"), "Lakeview")
        tick(lead.next_due - timedelta(minutes=16))
        self.assertNotIn("Follow-up due", self.texts(self.employee))
        for _ in range(2):  # a second round must not repeat it
            tick(lead.next_due - timedelta(minutes=14))
        self.assertEqual(self.employee.notifications.filter(text__startswith="Follow-up due").count(), 1)

    def test_open_lead_needs_next_step_and_lost_needs_reason(self):
        self.client.force_login(self.employee)
        self.assertContains(self.client.post("/leads/new/", self.new(next_due="")), "needs a next date")
        lead = self.lead()
        lost = Stage.objects.get(line="training", kind="lost")
        data = {"kind": "call", "outcome": "No budget", "stage": lost.pk}
        self.assertContains(self.client.post(f"/leads/{lead.pk}/", data), "Say why")
        self.client.post(f"/leads/{lead.pk}/", data | {"lost_reason": "budget"})
        lead.refresh_from_db()
        self.assertEqual((lead.stage, lead.next_due), (lost, None))
        self.assertTrue(AuditLog.objects.filter(lead=lead, field="stage", after="Lost").exists())

    def test_overdue_follow_up_must_get_a_new_step(self):
        lead = self.lead(due=self.now - timedelta(hours=2))
        self.client.force_login(self.employee)
        data = {"kind": "call", "outcome": "Spoke", "stage": lead.stage_id}
        self.assertContains(self.client.post(f"/leads/{lead.pk}/", data), "needs a next action")
        self.assertFalse(Activity.objects.exists())
        self.client.post(f"/leads/{lead.pk}/", data | {"next_action": "Visit", "next_due": local(self.now + timedelta(days=2))})
        lead.refresh_from_db()
        self.assertEqual(lead.next_action, "Visit")

    def test_duplicate_is_warned_then_allowed(self):
        self.client.force_login(self.employee)
        self.client.post("/leads/new/", self.new())
        again = self.new(org_name="Other name", contact_phone="9876543210")
        self.assertContains(self.client.post("/leads/new/", again), "same phone as Lakeview")
        self.client.post("/leads/new/", again | {"save_anyway": "on"})
        self.assertEqual(Lead.objects.count(), 2)
        self.assertTrue(DuplicateIndex().find("Lakeveiw", fuzzy=True))

    def test_score_explains_itself_and_leaves_out_stale(self):
        self.lead(org="Due", due=self.now - timedelta(hours=1), value=100)
        self.lead(org="Quiet", last_activity=self.now - timedelta(days=8))
        ranked = rank_leads(self.employee, self.now)
        self.assertEqual([r["lead"].organisation.name for r in ranked], ["Due"])
        self.assertIn("follow-up", ranked[0]["why"])


class PermissionTests(Base):
    def test_lead_visibility_by_direct_link(self):
        lead = self.lead(value=98765)
        url = f"/leads/{lead.pk}/"
        expected = {self.consultant: 404, self.other: 404, self.trainer: 404, self.employee: 200, self.manager: 200, self.director: 200}
        for user, status in expected.items():
            self.client.force_login(user)
            for path in (url, url + "edit/"):
                self.assertEqual(self.client.get(path).status_code, status, (user, path))
        AuditLog.objects.create(actor=self.admin, lead=lead, field="value", after="98765")
        lead.shared_with.add(self.consultant)
        self.client.force_login(self.consultant)
        for path in (url, url + "edit/", "/leads/"):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, "98,765")
            self.assertNotContains(page, "98765")

    def test_consultant_cannot_change_value_or_owner(self):
        lead = self.lead(value=500)
        lead.shared_with.add(self.consultant)
        self.client.force_login(self.consultant)
        self.client.post(f"/leads/{lead.pk}/edit/", {
            "stage": lead.stage_id, "source": "x", "next_action": "y", "next_due": local(lead.next_due), "value": 1, "owner": self.consultant.pk,
        })
        lead.refresh_from_db()
        self.assertEqual((lead.next_action, lead.value, lead.owner), ("y", 500, self.employee))

    def test_trainer_reads_the_lead_of_their_session_only(self):
        lead = self.lead()
        self.session(lead=lead)
        self.client.force_login(self.trainer)
        self.assertEqual(self.client.get(f"/leads/{lead.pk}/").status_code, 200)
        self.assertEqual(self.client.post(f"/leads/{lead.pk}/", {}).status_code, 403)
        self.assertEqual(self.client.get("/leads/new/").status_code, 403)

    def test_admin_sees_any_plan_and_others_do_not(self):
        day = timezone.localdate() - timedelta(days=4)
        Plan.objects.create(user=self.employee, date=day).items.create(text="Visit Sunrise")
        url = f"/?user={self.employee.pk}&date={day}"
        for user, status in {self.admin: 200, self.manager: 200, self.other: 404}.items():
            self.client.force_login(user)
            page = self.client.get(url)
            self.assertEqual(page.status_code, status)
            if status == 200:
                self.assertContains(page, "Visit Sunrise")
        self.assertEqual(self.client.get("/team/").status_code, 403)

    def test_removed_user_is_out_at_once_and_leads_move(self):
        lead, event = self.lead(), self.session()
        url = f"/settings/users/{self.employee.pk}/remove/"
        self.client.force_login(self.admin)
        self.client.post(url, {})
        self.assertTrue(User.objects.get(pk=self.employee.pk).is_active, "open leads need a new owner first")
        self.client.post(url, {"new_owner": self.manager.pk})
        lead.refresh_from_db()
        self.assertEqual(lead.owner, self.manager)
        self.client.force_login(User.objects.get(pk=self.employee.pk))
        self.assertEqual(self.client.get("/").status_code, 302)
        self.client.force_login(self.admin)
        self.client.post(f"/settings/users/{self.trainer.pk}/remove/", {})
        event.refresh_from_db()
        self.assertEqual((event.status, event.invites.get().response), ("tentative", "declined"))

    def test_attachment_follows_lead_permission(self):
        activity = Activity.objects.create(lead=self.lead(), user=self.employee, outcome="x", attachment="activities/none.txt")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(f"/attachments/{activity.pk}/").status_code, 404)


class EventTests(Base):
    def test_trainer_cannot_be_double_booked_or_booked_on_leave(self):
        first = self.session()
        with self.assertRaises(ValidationError):
            self.session(first.start + timedelta(hours=1))
        self.session(first.end)  # back to back is fine
        day = self.now + timedelta(days=10)
        save_event(Event(kind="leave", title="Leave", organiser=self.trainer, start=day, end=day + timedelta(days=1)), [], self.trainer)
        with self.assertRaises(ValidationError):
            self.session(day + timedelta(hours=3))

    def test_reschedule_tells_trainer_and_resets_confirmation(self):
        event = self.session()
        respond(event.invites.get(), "accepted")
        event.refresh_from_db()
        self.assertEqual(event.status, "confirmed")
        self.client.force_login(self.employee)
        target = timezone.localdate(event.start) + timedelta(days=1)
        self.assertEqual(self.client.post("/move/", {"key": f"event:{event.pk}", "date": target}).status_code, 200)
        event.refresh_from_db()
        self.assertEqual((event.status, event.invites.get().response), ("tentative", "pending"))
        self.assertIn("changed Seminar", self.texts(self.trainer))

    def test_director_sees_confirmed_meetings(self):
        start = self.now + timedelta(days=2)
        event = Event(kind="director", title="Big pitch", organiser=self.employee, start=start, end=start + timedelta(hours=1))
        save_event(event, {self.director}, self.employee)
        self.client.force_login(self.director)
        self.assertNotIn(event, self.client.get("/").context["lined_up"])
        self.client.post(f"/events/{event.pk}/", {"response": "accepted"})
        self.assertIn(event, self.client.get("/").context["lined_up"])

    def test_every_form_opens_and_saves(self):
        self.client.force_login(self.employee)
        data = {"title": "T", "mode": "online", "trainer": self.trainer.pk, "repeat": 1}
        for n, kind in enumerate(Event.Kind.values):
            self.assertEqual(self.client.get(f"/events/new/{kind}/").status_code, 200)
            start = self.now + timedelta(days=20 + n)
            people = [self.director.pk] if kind == "director" else []
            page = self.client.post(f"/events/new/{kind}/", data | {"start": local(start), "end": local(start + timedelta(hours=1)), "people": people})
            self.assertEqual(page.status_code, 302, kind)
            self.assertEqual(self.client.get(page.url).status_code, 200)
            self.assertEqual(self.client.get(page.url + "edit/").status_code, 200)


class ReminderTests(Base):
    def at(self, day, hour, minute=0):
        return datetime.combine(day, time(hour, minute), IST)

    def test_manager_hears_after_two_working_days(self):
        friday = datetime(2026, 12, 11).date()
        self.lead(due=self.at(friday, 15), last_activity=self.at(friday, 9))
        tick(self.at(friday + timedelta(days=3), 9, 5))  # Monday: one working day
        self.assertNotIn("overdue since", self.texts(self.manager))
        tick(self.at(friday + timedelta(days=4), 9, 5))
        self.assertIn("overdue since", self.texts(self.manager))
        self.assertIn("OVERDUE", self.texts(self.employee))
        self.assertEqual(working_days_between(friday, friday + timedelta(days=4)), 2)

    def test_session_reminders_and_silence_alert(self):
        event = self.session(self.now + timedelta(days=9))
        for before in (timedelta(days=7), timedelta(days=1), timedelta(hours=2)):
            tick(event.start - before + timedelta(minutes=1))
        self.assertEqual(self.trainer.notifications.filter(text__startswith="Reminder").count(), 3)
        self.assertIn("has not answered", self.texts(self.employee))

    def test_evening_nudge(self):
        today = timezone.localdate()
        Plan.objects.create(user=self.employee, date=today).items.create(text="x")
        tick(self.at(today, 18, 29))
        self.assertNotIn("close your day", self.texts(self.employee))
        tick(self.at(today, 18, 31))
        self.assertIn("close your day", self.texts(self.employee))

    def test_failed_email_is_logged_and_retried(self):
        self.session()
        with patch("desk.reminders.send_mail", side_effect=OSError("mail server down")):
            for n in range(3):
                send_emails(timezone.now() + timedelta(minutes=6 * n))
                note = Notification.objects.get()
                self.assertEqual(note.email_status, "failed" if n == 2 else "queued")
        self.assertIn("mail server down", note.email_detail)
        Notification.objects.update(email_status="queued")
        send_emails(timezone.now() + timedelta(hours=1))
        self.assertEqual(mail.outbox[0].to, [self.trainer.email])

    def test_quiet_hours_over_midnight(self):
        self.employee.quiet_start, self.employee.quiet_end = time(21), time(8)
        day = datetime(2026, 12, 14).date()
        self.assertEqual(after_quiet_hours(self.employee, self.at(day, 22)), self.at(day + timedelta(days=1), 8))
        self.assertEqual(after_quiet_hours(self.employee, self.at(day, 7)), self.at(day, 8))
        self.assertEqual(after_quiet_hours(self.employee, self.at(day, 12)), self.at(day, 12))


class PlanAndImportTests(Base):
    def test_plan_prefills_and_wants_reasons(self):
        lead = self.lead(due=self.now - timedelta(hours=1))
        self.client.force_login(self.employee)
        today = str(timezone.localdate())
        self.client.post("/plan/", {"date": today, "pick": [f"lead:{lead.pk}"], "extra": ["Write report", ""]})
        items = list(Plan.objects.get().items.all())
        self.assertEqual([i.lead for i in items], [lead, None])
        self.client.post("/plan/", {"date": today, f"status-{items[0].pk}": "dropped", f"status-{items[1].pk}": "done", "evening_update": "Good"})
        self.assertEqual([i.status for i in Plan.objects.get().items.all()], ["planned", "done"])
        self.assertContains(self.client.get("/"), "Good")

    def test_excel_import_previews_then_saves(self):
        self.lead(org="Sunrise College")
        book, data = Workbook(), io.BytesIO()
        for row in (
            ["College", "Contact person", "Mobile", "Amount", "Follow-up date"],
            ["Lakeview", "Dev", 9876543210, "1,50,000", datetime(2027, 1, 5)],
            ["Sunrise College", "Asha", "", "", ""],
            ["Bad row", "", "", "lots", ""],
            ["", "No name", "", "", ""],
        ):
            book.active.append(row)
        book.save(data)
        self.client.force_login(self.employee)
        self.client.post("/leads/import/", {"file": SimpleUploadedFile("leads.xlsx", data.getvalue())})
        page = self.client.get("/leads/import/")
        self.assertEqual((page.context["good"], page.context["duplicates"], page.context["errors"]), (1, 1, 2))
        self.assertEqual(Lead.objects.count(), 1)
        columns = {f"col-{f}": "" if chosen is None else chosen for f, _, chosen in page.context["fields"]}
        self.client.post("/leads/import/", columns | {"line": "training", "owner": self.employee.pk, "save": ""})
        lead = Lead.objects.get(organisation__name="Lakeview")
        self.assertEqual((lead.value, lead.contact.phone, lead.owner), (150000, "9876543210", self.employee))
        self.assertEqual(timezone.localtime(lead.next_due).date(), datetime(2027, 1, 5).date())


class SecurityTests(Base):
    def test_two_step_sign_in(self):
        self.employee.set_password("long-enough-pw")
        self.employee.totp_secret, self.employee.totp_on = totp.new_secret(), True
        self.employee.save()
        details = {"username": "Employee@Example.com", "password": "long-enough-pw"}
        self.assertRedirects(self.client.post("/login/", details), "/login/code/")
        self.assertEqual(self.client.get("/").status_code, 302, "the password alone must not sign anyone in")
        self.client.post("/login/code/", {"code": "000000"})
        self.assertEqual(self.client.get("/").status_code, 302)
        code = totp.code_at(self.employee.totp_secret, int(time_now()) // 30)
        self.assertRedirects(self.client.post("/login/code/", {"code": code}), "/")
        self.client.post("/logout/")
        self.client.post("/login/", details)
        self.client.post("/login/code/", {"code": code})
        self.assertEqual(self.client.get("/").status_code, 302, "a code works once")

    def test_totp_matches_the_standard(self):
        # RFC 6238 appendix B, SHA-1, time 59: 94287082, of which apps show the last six digits
        self.assertEqual(totp.code_at("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", 1), "287082")

    def test_wrong_passwords_are_slowed_down(self):
        cache.clear()
        for _ in range(8):
            self.client.post("/login/", {"username": "a@b.co", "password": "no"})
        self.assertContains(self.client.post("/login/", {"username": "a@b.co", "password": "no"}), "Too many wrong passwords")
        cache.clear()

    def test_new_person_chooses_a_password_from_the_link(self):
        self.client.force_login(self.admin)
        role = Group.objects.get(name="Trainer").pk
        self.client.post("/settings/users/new/", {"first_name": "Nina", "username": "Nina@Example.com", "timezone": "Asia/Kolkata", "groups": [role]})
        nina = User.objects.get(username="nina@example.com")
        link = self.client.get(f"/settings/users/{nina.pk}/").context["link"].replace("http://localhost:8000", "")
        self.client.logout()
        form = self.client.get(link, follow=True)
        self.client.post(form.request["PATH_INFO"], {"new_password1": "a-good-long-one", "new_password2": "a-good-long-one"})
        self.assertTrue(self.client.login(username="nina@example.com", password="a-good-long-one"))
        self.assertContains(self.client.get(link, follow=True), "expired or was already used")

    def test_settings_are_for_the_super_admin_only(self):
        for user in (self.director, self.manager, self.employee, self.trainer):
            self.client.force_login(user)
            for name in ("users", "new_user", "stages", "general", "audit", "emails", "deleted", "system"):
                self.assertEqual(self.client.get(reverse(name)).status_code, 403, (user, name))
        self.assertEqual(self.client.post(f"/settings/users/{self.other.pk}/remove/").status_code, 403)

    def test_admin_cannot_lock_everyone_out(self):
        self.client.force_login(self.admin)
        self.client.post(f"/settings/users/{self.admin.pk}/remove/", {})
        self.client.post(f"/settings/users/{self.admin.pk}/edit/", {"first_name": "A", "username": "admin@example.com", "timezone": "Asia/Kolkata"})
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active and self.admin.is_superuser)

    def test_bulk_and_next_stay_inside(self):
        mine, theirs = self.lead(), self.lead(owner=self.other, org="Elsewhere")
        self.client.force_login(self.manager)
        page = self.client.post("/leads/bulk/", {"lead": [mine.pk, theirs.pk], "action": f"owner:{self.manager.pk}", "next": "https://evil.example/"})
        self.assertEqual(page.url, "/leads/")
        mine.refresh_from_db(), theirs.refresh_from_db()
        self.assertEqual((mine.owner, theirs.owner), (self.manager, self.other))
        self.client.force_login(self.employee)
        self.assertEqual(self.client.post("/leads/bulk/", {}).status_code, 403)
        self.assertEqual(self.client.get("/leads/export/").status_code, 403)

    def test_export_never_writes_formulas(self):
        self.lead(org="=HYPERLINK(1)")
        self.client.force_login(self.director)
        sheet = load_workbook(io.BytesIO(self.client.get("/leads/export/").content)).active
        self.assertEqual((sheet["A2"].value, sheet["A2"].data_type), ("=HYPERLINK(1)", "s"))


class DeliveryTests(Base):
    def test_weekly_series_is_all_or_nothing(self):
        start = self.now + timedelta(days=3)
        self.session(start + timedelta(weeks=2))
        self.client.force_login(self.employee)
        data = {"title": "Weekly lab", "start": local(start), "end": local(start + timedelta(hours=1)), "trainer": self.trainer.pk, "mode": "online", "repeat": 4}
        self.assertContains(self.client.post("/events/new/session/", data), "is busy")
        self.assertEqual(Event.objects.filter(title="Weekly lab").count(), 0)
        data |= {"start": local(start + timedelta(hours=5)), "end": local(start + timedelta(hours=6))}
        page = self.client.post("/events/new/session/", data)
        self.assertEqual(Event.objects.filter(title="Weekly lab").count(), 4)
        self.assertEqual(self.trainer.notifications.filter(text__contains="Weekly lab").count(), 1)
        self.client.force_login(self.trainer)
        self.client.post(page.url, {"response": "accepted", "whole_series": "on"})
        self.assertEqual(Event.objects.filter(title="Weekly lab", status="confirmed").count(), 4)
        self.client.force_login(self.employee)
        self.client.post(page.url + "cancel/", {"series": "on"})
        self.assertEqual(Event.objects.filter(title="Weekly lab", status="cancelled").count(), 4)

    def test_finished_session_gives_the_owner_a_follow_up(self):
        lead = self.lead()
        event = self.session(self.now - timedelta(hours=3), lead=lead)
        self.client.force_login(self.trainer)
        self.client.post(f"/events/{event.pk}/close/", {"attendance": "", "feedback": ""})
        event.refresh_from_db()
        self.assertNotEqual(event.status, "completed")
        self.client.post(f"/events/{event.pk}/close/", {"attendance": 40, "feedback": "Good"})
        event.refresh_from_db()
        self.assertEqual((event.status, event.attendance), ("completed", 40))
        self.assertEqual(Event.objects.get(kind="task").organiser, lead.owner)

    def test_meeting_notes_and_action_items(self):
        start = self.now - timedelta(hours=1)
        event = Event(kind="client", title="Scope", organiser=self.employee, start=start, end=self.now)
        save_event(event, {self.other}, self.employee)
        self.client.force_login(self.other)
        self.client.post(f"/events/{event.pk}/minutes/", {"minutes": "Agreed scope"})
        self.client.post(f"/events/{event.pk}/actions/", {"title": "Send quote", "owner": self.employee.pk, "due": local(self.now + timedelta(days=1))})
        self.assertIn("Send quote", self.texts(self.employee))
        self.client.force_login(self.consultant)
        self.assertEqual(self.client.post(f"/events/{event.pk}/minutes/", {"minutes": "x"}).status_code, 404)

    def test_board_moves_plain_stages_and_asks_for_details_otherwise(self):
        lead = self.lead()
        self.client.force_login(self.employee)
        url = f"/leads/{lead.pk}/stage/"
        stages = {s.name: s for s in Stage.objects.filter(line="training")}
        self.assertEqual(self.client.post(url, {"stage": stages["Proposal"].pk}).status_code, 200)
        self.assertEqual(self.client.post(url, {"stage": stages["Lost"].pk}).status_code, 409)
        self.assertEqual(self.client.post(url, {"stage": Stage.objects.filter(line="radar").first().pk}).status_code, 404)
        lead.refresh_from_db()
        self.assertEqual(lead.stage, stages["Proposal"])

    def test_calendar_feed_and_file(self):
        event = self.session(lead=self.lead())
        feed = self.client.get(f"/calendar/{self.trainer.calendar_token}.ics").content.decode()
        self.assertIn("SUMMARY:Seminar", feed)
        self.assertTrue(all(len(line.encode()) <= 75 for line in feed.split("\r\n")))
        self.assertEqual(self.client.get("/calendar/00000000-0000-0000-0000-000000000000.ics").status_code, 404)
        self.client.force_login(self.trainer)
        self.assertEqual(self.client.get(f"/events/{event.pk}/event.ics").status_code, 200)
        self.assertEqual(ics._escape("a,b;c\\d\ne"), "a\\,b\\;c\\\\d\\ne")

    def test_totals_leave_out_currencies_without_a_rate(self):
        self.lead(value=1000, org="A")
        self.lead(value=10, currency="USD", org="B")
        data = reports.sales(self.director, list(User.objects.all()), "", self.now - timedelta(days=30))
        self.assertEqual((data["tiles"][0][1], data["missing"]), ("₹1,000", ["USD"]))
        Config.objects.update(usd_rate=80)
        data = reports.sales(self.director, list(User.objects.all()), "", self.now - timedelta(days=30))
        self.assertEqual((data["tiles"][0][1], data["missing"]), ("₹1,800", []))

    def test_money_is_short(self):
        self.assertEqual([money(v) for v in (950, 150000, 12500000)], ["₹950", "₹1.5 L", "₹1.25 Cr"])
        self.assertEqual(money(120000, "AED"), "AED 120K")

    def test_two_reminder_processes_send_one_email(self):
        self.session()
        with patch("desk.reminders.send_mail", side_effect=lambda *a, **k: send_emails()) as sender:
            send_emails()
        self.assertEqual(sender.call_count, 1)


class NavigationTests(Base):
    def test_the_date_between_the_arrows_follows_the_page(self):
        self.client.force_login(self.manager)
        for url, label, before, after in (
            ("/?date=2030-03-01", "Fri 1 Mar 2030", "2030-02-28", "2030-03-02"),
            ("/team/?date=2030-03-01", "Fri 1 Mar 2030", "2030-02-28", "2030-03-02"),
            ("/week-plan/?date=2030-03-01", "25 Feb to 3 Mar 2030", "2030-02-24", "2030-03-04"),
            ("/calendar/?date=2030-03-06", "4 to 10 Mar 2030", "2030-03-03", "2030-03-11"),
            ("/calendar/?date=2030-12-31&view=month", "December 2030", "2030-11-30", "2031-01-01"),
        ):
            page = self.client.get(url)
            self.assertContains(page, f">{label}</button>")
            for day in (before, after):
                self.assertContains(page, f"date={day}")
            self.assertRegex(page.content.decode(), r">(Today|This week|This month)</a>")
        page = self.client.get("/")
        self.assertContains(page, ">Today, ")
        self.assertNotContains(page, ">Today</a>")

    def test_odd_dates_and_ids_in_the_address_do_not_break_a_page(self):
        self.client.force_login(self.admin)
        for url in ("/", "/team/", "/week-plan/", "/calendar/", "/calendar/?view=month"):
            for day in ("0001-01-01", "9999-12-31", "soon"):
                self.assertEqual(self.client.get(url, {"date": day, "view": "month" if "month" in url else "week"}).status_code, 200, (url, day))
        for url in ("/?user=²", "/leads/?owner=²", "/reports/?owner=²", "/sessions/?person=²", "/targets/new/?leads=²", "/leads/new/?organisation=²"):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_a_stage_of_another_business_line_does_not_empty_the_list(self):
        lead = self.lead()
        other = Stage.objects.exclude(line=lead.line).first()
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(f"/leads/?line={lead.line}&stage={other.pk}"), lead.organisation.name)

    def test_the_page_knows_which_stage_means_lost_after_a_rename(self):
        lead = self.lead()
        lost = Stage.objects.get(line=lead.line, kind="lost")
        Stage.objects.filter(pk=lost.pk).update(name="Closed, no deal")
        self.client.force_login(self.admin)
        for url in (f"/leads/{lead.pk}/", f"/leads/{lead.pk}/edit/"):
            self.assertContains(self.client.get(url), f'data-lost="{lost.pk}"')

    def test_signed_in_pages_are_not_kept_by_the_browser(self):
        self.client.force_login(self.admin)
        self.assertIn("no-store", self.client.get("/")["Cache-Control"])


class CollegeTests(Base):
    HEADING = ["1. Unique College ID", "2. College Name", "8. Official Website", "13. District", "15. Area / Locality", "18. Map", "29. AI Programs", "41. Intake",
               "41e. AI Intake", "60. Phone", "61. Email", "S1. Scale pts", "S2. CS pts", "S9. Total pts", "79. Lead Priority"]
    ROW = ["C-1", "Lake College", "https://lake.example.com", "Medchal–Malkajgiri", "Bachupally", "https://maps.example.com/?q=1", "AI & ML (60)", 600, 60,
           "+91 98765 43210", "a@lake.example.com, b@lake.example.com", 20, 44, None, None]

    def row(self, **changes):
        return [changes.get(re.match(r"\w+", h)[0], v) for h, v in zip(self.HEADING, self.ROW)]

    def file(self, *rows, heading=None):
        book, out = Workbook(), io.BytesIO()
        book.active.append(["Notes"])
        part = book.create_sheet("Part")
        part.append(["1. Unique College ID", "2. College Name"])
        part.append(["C-99", "Only in a part sheet"])
        master = book.create_sheet("Master")
        for row in [heading or self.HEADING, *rows]:
            master.append(row)
        book.save(out)
        return SimpleUploadedFile("colleges.xlsx", out.getvalue())

    def sync(self, *rows, **extra):
        return colleges.save(colleges.build(colleges.read_rows(self.file(*rows, **extra))), self.admin)

    def test_syncing_again_updates_by_id_and_never_duplicates(self):
        self.assertEqual(self.sync(self.row(), self.row(**{"1": "C-2", "2": "Hill College"})), (2, 0))
        lake = College.objects.get(code="C-1")
        self.assertEqual((lake.points, lake.score, lake.priority, lake.has_ai, lake.email), (64, 7, "P1", True, "a@lake.example.com"))
        self.assertEqual(self.sync(self.row(), self.row(**{"1": "C-2", "2": "Hill College"})), (0, 0))
        # Renamed, rescored and reordered, with a new college, and without C-2.
        self.assertEqual(self.sync(self.row(**{"1": "C-3"}), self.row(**{"2": "Lake Institute", "S2": 20})), (1, 1))
        self.assertEqual(College.objects.count(), 3)
        lake.refresh_from_db()
        self.assertEqual((lake.name, lake.score, lake.priority), ("Lake Institute", 4, "P3"))

    def test_a_sheet_with_fewer_columns_keeps_the_rest(self):
        self.sync(self.row())
        self.sync(["C-1", 900, "new"], heading=["1. Unique College ID", "41. Intake", "99. Brand new column"])
        lake = College.objects.get()
        self.assertEqual((lake.name, lake.intake, lake.priority, lake.data["99"][1]), ("Lake College", 900, "P1", "new"))

    def test_bad_rows_and_unsafe_links_are_kept_out(self):
        rows = colleges.read_rows(self.file(self.row(**{"8": "javascript:alert(1)", "18": "javascript:alert(1)", "41": "Not available (Batch 1)", "29": "None listed (UG)", "41e": 0}),
                                            self.row(), self.row(**{"1": None}), self.row(**{"1": "C-4", "2": None})))
        items = colleges.build(rows)
        self.assertEqual([bool(i["error"]) for i in items], [False, True, True, True])
        colleges.save(items, self.admin)
        lake = College.objects.get()
        self.assertEqual((lake.website, lake.map_url, lake.intake, lake.has_ai), ("", "", None, False))
        for name, content in (("x.xlsx", b"junk"), ("x.csv", b"a,b")):
            with self.assertRaises(ValidationError):
                colleges.read_rows(SimpleUploadedFile(name, content))

    def test_upload_preview_and_save_on_the_page(self):
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get("/colleges/sync/").status_code, 403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.post("/colleges/sync/", {"file": self.file(self.row())}, follow=True), "Save these changes")
        self.assertFalse(College.objects.exists())
        self.assertContains(self.client.post("/colleges/sync/", {"save": ""}, follow=True), "1 added, 0 updated")

    def test_start_lead_links_the_college_and_warns_colleagues(self):
        self.sync(self.row(), self.row(**{"1": "C-2"}))
        lake = College.objects.get(code="C-1")
        self.client.force_login(self.employee)
        url = f"/leads/new/?college={lake.pk}"
        data = {k: v for k, v in self.client.get(url).context["form"].initial.items() if k != "high_priority"}
        self.assertEqual((data["org_name"], data["contact_phone"]), ("Lake College, Bachupally", "+91 98765 43210"))
        data |= {"next_due": local(self.now + timedelta(days=1)), "currency": "INR", "country": "India"}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        lake.refresh_from_db()
        lead = Lead.objects.get(organisation=lake.organisation)
        self.assertIn("C-1", lead.tags)
        self.sync(self.row(**{"2": "Lake Renamed"}))
        lake.refresh_from_db()
        self.assertEqual(lake.organisation, lead.organisation)
        self.client.force_login(self.other)
        page = self.client.get(f"/colleges/{lake.pk}/")
        self.assertContains(page, "A colleague already has a lead")
        self.assertNotContains(page, lead.get_absolute_url())
        self.assertEqual(self.client.get("/colleges/?lead=no").context["page"].paginator.count, 1)
        self.client.force_login(self.trainer)
        self.assertEqual(self.client.get("/colleges/").status_code, 403)

    def test_the_assistant_finds_the_top_colleges_of_a_place(self):
        self.sync(self.row(), self.row(**{"1": "C-2", "2": "Far", "13": "Khammam"}), self.row(**{"1": "C-3", "2": "Plain", "29": "None", "41e": 0}),
                  self.row(**{"1": "C-4", "2": "Best", "S1": 40}), self.row(**{"1": "C-5", "2": "Weak", "S2": 0}))
        ask = lambda user: json.loads(assistant.run_tool(user, "find_colleges", '{"location": "Medchal", "priority": "P1", "ai_programmes": true}'))
        self.assertEqual([c["name"] for c in ask(self.employee)["colleges"]], ["Best", "Lake College"])
        self.assertEqual(ask(self.trainer)["count"], 0)


class MyDayTests(Base):
    def test_one_list_in_time_order_with_everything_on_the_scale(self):
        day = timezone.localdate() + timedelta(days=1)
        at = lambda h, m=0: datetime.combine(day, time(h, m), IST)
        for kind, start, end in (("client", at(15), at(16)), ("internal", at(6, 30), at(16)), ("task", at(21), at(22)), ("leave", at(0), at(0) + timedelta(days=1))):
            event = Event.objects.create(kind=kind, title=f"The {kind}", organiser=self.employee, start=start, end=end, status="confirmed")
            Invite.objects.create(event=event, user=self.employee, response="accepted")
        self.lead(due=at(10))
        self.client.force_login(self.employee)
        data = self.client.get(f"/?date={day}").context
        self.assertEqual([str(r.get("event") or "lead") for r in data["rows"]], ["The leave", "The internal", "lead", "The client", "The task"])
        ruler = data["ruler"]
        self.assertEqual((ruler["hours"][0]["text"], ruler["lanes"], ruler["now"]), ("06:00", 2, None))
        self.assertEqual((len(ruler["blocks"]), len(ruler["dots"])), (2, 2))
        self.assertTrue(all(0 <= x["left"] <= 100 for x in ruler["blocks"] + ruler["dots"]))

    def test_booking_from_a_chosen_day_starts_on_that_day(self):
        self.client.force_login(self.employee)
        self.assertContains(self.client.get("/?date=2030-03-01"), "/events/new/client/?date=2030-03-01")
        self.assertContains(self.client.get("/events/new/client/?date=2030-03-01"), "2030-03-01T10:00")

    def test_the_page_follows_the_clock(self):
        self.client.force_login(self.employee)
        today = datetime.combine(timezone.localdate(), time(), IST)
        event = Event.objects.create(kind="client", title="Morning call", organiser=self.employee, start=today + timedelta(hours=9), end=today + timedelta(hours=10), status="confirmed")
        Invite.objects.create(event=event, user=self.employee, response="accepted")
        self.lead(due=today + timedelta(hours=18))
        for hour, name, greeting, line in ((7, "dawn", "morning", False), (14, "noon", "afternoon", True), (17, "dusk", "evening", True), (23, "night", "evening", False)):
            with patch("django.utils.timezone.now", return_value=today + timedelta(hours=hour)):
                page = self.client.get("/")
            self.assertEqual(page.context["sky"]["name"], name)
            self.assertContains(page, f"Good {greeting}")
            self.assertEqual("now-line" in page.content.decode(), line, hour)


MEET_NOTES = """**Dec 22, 2026**
# Daily scrum
### Summary
Short **summary**.

### Next steps
- [ ] \\[Asha\\] Call Lakeview

*You should review Gemini's notes to make sure they're accurate.*

# Full notes
### Summary
A much longer summary of the same call.
### Decisions
* Quotes go out in [one day](https://example.com)
### Next steps
- [ ] \\[Asha\\] Call Lakeview
- [ ] Send the quote
### Details
Private detail worth 50 lakh.
"""
GOOGLE = {"GOOGLE_CLIENT_ID": "id", "GOOGLE_CLIENT_SECRET": "s", "GOOGLE_REFRESH_TOKEN": "r", "SCRUM_FOLDER": "https://drive.google.com/drive/folders/abc_1?usp=x"}


@override_settings(OPENROUTER_API_KEY="")
class WrapUpTests(Base):
    def test_a_past_meeting_waits_on_my_day_until_it_is_closed(self):
        start = self.now - timedelta(days=3)
        event = Event.objects.create(kind="client", title="Scope call", organiser=self.employee, start=start, end=start + timedelta(hours=1))
        self.client.force_login(self.employee)
        self.assertContains(self.client.get("/"), "Wrap up")
        self.client.post(f"/events/{event.pk}/close/", {"next": "/"})
        self.assertNotContains(self.client.get("/"), "Wrap up")
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get("/"), "Scope call")

    def test_a_stage_clicked_by_mistake_does_not_count_as_reached(self):
        lead = self.lead()
        Lead.objects.filter(pk=lead.pk).update(created=self.now - timedelta(days=9))
        for days, seconds, before, after in ((8, 0, "New", "Proposal"), (8, 2, "Proposal", "Contacted")):
            change = AuditLog.objects.create(actor=self.employee, lead=lead, field="stage", before=before, after=after)
            AuditLog.objects.filter(pk=change.pk).update(at=self.now - timedelta(days=days, seconds=-seconds))
        data = reports.sales(self.admin, [self.employee], "training", self.now - timedelta(days=30))
        rows = {r["label"]: r["value"] for r in next(c for c in data["charts"] if c["title"].startswith("Stages"))["rows"]}
        self.assertEqual(rows["New"], 1)
        self.assertEqual(rows["Proposal"], 0)

    def test_dead_ends_lead_somewhere(self):
        note = Notification.objects.create(user=self.employee, text="Welcome", url="/reset/MQ/abc/", key="w")
        lead = self.lead()
        self.client.force_login(self.employee)
        self.assertRedirects(self.client.post(f"/notifications/{note.pk}/"), "/")
        self.assertContains(self.client.get(f"/events/new/client/?lead={lead.pk}"), f'href="/leads/{lead.pk}/">Cancel')

    def test_an_organisation_can_be_linked_to_its_college_and_unlinked(self):
        lead = self.lead()
        college = College.objects.create(code="C1", name="Sunrise College", synced=self.now)
        self.client.force_login(self.employee)
        data, url = {"name": "Sunrise College", "country": "India"}, f"/organisations/{lead.organisation_id}/edit/"
        self.client.post(url, {**data, "college": college.pk})
        self.assertEqual(lead.organisation.colleges.get(), college)
        self.client.post(url, data)
        self.assertFalse(lead.organisation.colleges.exists())


class ScrumTests(Base):
    def test_the_person_named_in_brackets_is_chosen_only_when_certain(self):
        people = [User(first_name=a, last_name=b) for a, b in (("Mohd", "Anas"), ("Mohammed", "Sagar"), ("Asha", "Rao"), ("Asha", "Iyer"))]
        for text, want in (("Call (Mohammed Anas, by Friday)", people[0]), ("Call (Sagar)", people[1]), ("Call (Asha)", None), ("Call (Asha Iyer)", people[3]),
                           ("Call (Mohd)", None), ("Call Sagar", None), ("Call", None)):
            self.assertEqual(scrum.named_in(text, people), want, text)

    def call(self, status="confirmed"):
        call = scrum.import_text(timezone.localdate(), MEET_NOTES)
        Scrum.objects.filter(pk=call.pk).update(status=status)
        return Scrum.objects.get(pk=call.pk)

    def test_notes_are_split_into_sections(self):
        found = scrum.parse_notes(MEET_NOTES)
        self.assertEqual(found["summary"], "Short summary.")
        self.assertEqual(found["decisions"], "Quotes go out in one day")
        self.assertEqual(found["actions"], "[Asha] Call Lakeview\nSend the quote")
        self.assertEqual(scrum.parse_notes("Just\n- text")["summary"], "Just\ntext")

    def test_only_the_super_admin_sees_a_call_until_it_is_confirmed(self):
        call = self.call("draft")
        scrum.import_text(call.date, "Secret transcript", transcript=True)
        for user in (self.director, self.manager, self.employee, self.consultant, self.trainer):
            self.client.force_login(user)
            self.assertNotContains(self.client.get("/scrum/"), "Short summary")
            for url in (f"/scrum/{call.pk}/", f"/scrum/{call.pk}/edit/"):
                self.assertIn(self.client.get(url).status_code, (403, 404))
            for url in (f"/scrum/{call.pk}/edit/", f"/scrum/{call.pk}/hide/", "/scrum/check/", f"/scrum/{call.pk}/tasks/"):
                self.assertIn(self.client.post(url, {"confirm": "1", "summary": "x", "text": "x", "owner": user.pk}).status_code, (403, 404))
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(f"/scrum/{call.pk}/edit/"), "50 lakh")
        self.client.post(f"/scrum/{call.pk}/edit/", {"summary": "Checked", "decisions": "", "actions": "Call", "confirm": "1"})
        self.client.force_login(self.consultant)
        page = self.client.get("/scrum/")
        self.assertContains(page, "Checked")
        self.assertNotContains(page, "50 lakh")
        self.assertNotContains(page, "Secret transcript")

    def test_every_day_is_kept_as_a_card_and_one_day_is_never_overwritten_by_mistake(self):
        self.client.force_login(self.admin)
        today = timezone.localdate()
        days = [today, today - timedelta(days=1), today - timedelta(days=40)]
        for n, day in enumerate(days):
            self.client.post("/scrum/new/", {"date": day, "notes": f"Notes number {n}"})
        self.assertEqual(Scrum.objects.count(), 3)
        page = self.client.get("/scrum/")
        shown = re.findall(r"Notes number \d", page.content.decode())
        self.assertEqual(shown, ["Notes number 0", "Notes number 1", "Notes number 2"])
        self.assertNotContains(self.client.get(f"/scrum/?month={days[2]:%Y-%m}"), "Notes number 0")
        self.assertEqual(self.client.get("/scrum/?month=2026-99").status_code, 200)
        again = {"date": today, "notes": "Afternoon notes"}
        self.assertNotContains(self.client.get("/scrum/new/"), 'type="checkbox"')
        refused = self.client.post("/scrum/new/", again)
        self.assertContains(refused, "There is already a call")
        self.assertContains(refused, '<input type="checkbox" name="same_day"')
        self.assertEqual(Scrum.objects.get(date=today).summary, "Notes number 0")
        self.client.post("/scrum/new/", again | {"same_day": "on"})
        self.assertEqual(Scrum.objects.get(date=today).summary, "Notes number 0\nAfternoon notes")
        Scrum.objects.exclude(date=today).update(status="confirmed")
        self.client.force_login(self.trainer)
        first, last = Scrum.objects.get(date=days[2]), Scrum.objects.get(date=days[1])
        self.assertContains(self.client.get(first.get_absolute_url()), last.get_absolute_url())
        self.assertNotContains(self.client.get(last.get_absolute_url()), "Afternoon")
        self.assertNotContains(self.client.get("/scrum/"), "Afternoon")

    def test_every_role_adds_for_themselves_and_it_is_in_tomorrows_calendar(self):
        call = self.call()
        for user in (self.admin, self.manager, self.employee, self.consultant, self.trainer):
            self.client.force_login(user)
            for _ in range(2):  # pressing twice makes one task
                self.client.post(f"/scrum/{call.pk}/tasks/", {"text": "Send the quote", "owner": user.pk})
            event = Event.objects.calendar_of(user).get()
            self.assertEqual(timezone.localdate(event.start), timezone.localdate() + timedelta(days=1))

    def test_a_task_for_someone_else_waits_for_their_yes(self):
        call, tomorrow = self.call(), timezone.localdate() + timedelta(days=1)
        self.client.force_login(self.trainer)
        self.client.post(f"/scrum/{call.pk}/tasks/", {"text": "Send the quote", "owner": self.consultant.pk})
        task = ScrumTask.objects.get()
        self.assertIn("asks you to take on a task", self.texts(self.consultant))
        self.assertFalse(Event.objects.exists())
        self.assertEqual(self.client.post(f"/scrum/tasks/{task.pk}/answer/", {"response": "accepted"}).status_code, 404)
        self.client.force_login(self.consultant)
        self.assertContains(self.client.get("/"), "Send the quote")
        self.assertNotContains(self.client.get(f"/calendar/?date={tomorrow}"), "Send the quote")
        for _ in range(2):
            self.client.post(f"/scrum/tasks/{task.pk}/answer/", {"response": "accepted"})
        self.assertEqual(Event.objects.calendar_of(self.consultant).count(), 1)
        self.assertContains(self.client.get(f"/calendar/?date={tomorrow}"), "Send the quote")
        self.assertIn("accepted your task", self.texts(self.trainer))

    def test_a_declined_task_never_reaches_a_calendar_and_a_late_yes_counts_from_today(self):
        call = self.call()
        task = scrum.ask(call, "Send the quote", self.employee, self.manager)
        scrum.answer(task, False)
        self.assertFalse(Event.objects.exists())
        self.assertIn("declined your task", self.texts(self.manager))
        again = scrum.ask(call, "Send the quote", self.employee, self.manager)
        ScrumTask.objects.filter(pk=again.pk).update(day=timezone.localdate() - timedelta(days=3))
        self.assertEqual(timezone.localdate(scrum.answer(again, True).event.start), timezone.localdate())

    @override_settings(**GOOGLE)
    def test_drive_files_become_one_draft_and_are_read_once(self):
        old, new = (self.now - timedelta(hours=1)).isoformat(), self.now.isoformat()
        files = [{"id": "n1", "name": "Scrum - Notes by Gemini", "createdTime": old, "modifiedTime": old},
                 {"id": "t1", "name": "Scrum - Transcript", "createdTime": old, "modifiedTime": old},
                 {"id": "n2", "name": "Still being written", "createdTime": old, "modifiedTime": new}]
        for f in files:
            f["exportLinks"] = {"text/markdown": f"https://docs.google.com/export?id={f['id']}"}

        def google(url, token, **query):
            if url == scrum.FILES_URL:
                self.assertIn("'abc_1' in parents", query["q"])
                return json.dumps({"files": files})
            return "Asha: hello" if url.endswith("id=t1") else MEET_NOTES

        with patch.object(scrum, "token_request", return_value={"access_token": "t"}), patch.object(scrum, "_get", side_effect=google) as get:
            self.assertEqual(scrum.check(self.now), (2, ""))
            calls = get.call_count
            self.assertEqual(scrum.check(self.now + timedelta(minutes=1)), (0, ""))
            self.assertEqual(get.call_count, calls)  # not asked again within five minutes
            Scrum.objects.update(status="confirmed", summary="Checked")
            self.assertEqual(scrum.check(self.now + timedelta(minutes=9))[0], 1)
        call = Scrum.objects.get()
        self.assertEqual((call.files, call.transcript, call.summary), (["n1", "t1", "n2"], "Asha: hello", "Checked"))
        self.assertIn("ready", self.texts(self.admin))
        self.assertEqual(self.employee.notifications.count(), 0)
        files[:] = [files[0] | {"id": "n3", "name": "Scrum – 2026/01/05 23:50 IST – Notes by Gemini"}]
        with patch.object(scrum, "token_request", return_value={"access_token": "t"}), patch.object(scrum, "_get", side_effect=google):
            scrum.check(self.now, force=True)
        self.assertTrue(Scrum.objects.filter(date="2026-01-05").exists())  # the day in the name, not the day the file was made

    @override_settings(OPENROUTER_API_KEY="key")
    def test_ai_breaks_notes_down_and_nothing_is_shared_or_saved_by_it_alone(self):
        found = {"summary": "Quotes are late.", "key_points": ["Lakeview\nwaits"], "decisions": [], "tasks": ["Send the quote (Asha)", " ", "Book the hall"]}

        def openrouter(content):
            return patch("desk.assistant.urlopen", side_effect=lambda *a, **k: io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode()))

        self.client.force_login(self.admin)
        day = timezone.localdate()
        with openrouter(json.dumps(found)) as sent:
            self.client.post("/scrum/new/", {"date": day, "notes": "One long paragraph."})
        body = json.loads(sent.call_args.args[0].data)
        self.assertEqual((body["provider"]["data_collection"], body["messages"][1]["content"]), ("deny", "One long paragraph."))
        call = Scrum.objects.get()
        self.assertEqual((call.status, call.summary, call.key_points, call.actions), ("draft", "Quotes are late.", "Lakeview waits", "Send the quote (Asha)\nBook the hall"))
        Scrum.objects.update(status="confirmed", summary="Checked")
        with openrouter(json.dumps(found)):
            self.assertContains(self.client.post(f"/scrum/{call.pk}/edit/", {"ai": "1"}), "Quotes are late.")
        call.refresh_from_db()
        self.assertEqual(call.summary, "Checked")
        for broken in ("cut off {", "[]", None):
            with openrouter(broken), self.assertLogs("desk.assistant") if broken != "[]" else patch("sys.stdout"):
                self.client.post("/scrum/new/", {"date": day - timedelta(days=1), "notes": MEET_NOTES, "same_day": "on"})
            self.assertIn("Send the quote", Scrum.objects.get(date=day - timedelta(days=1)).actions)  # split by headings instead

    def test_deleting_a_call_keeps_accepted_tasks_and_never_brings_it_back(self):
        call = self.call()
        Scrum.objects.filter(pk=call.pk).update(files=["n1"])
        other = scrum.import_text(call.date - timedelta(days=1), "Another day")
        mine = scrum.ask(call, "Call Lakeview", self.trainer, self.trainer)
        scrum.ask(call, "Send the quote", self.employee, self.trainer)
        scrum.tell_admins("Ready", call.get_absolute_url(), "k", self.now)
        url = f"/scrum/{call.pk}/delete/"
        for user in (self.director, self.manager, self.employee, self.consultant, self.trainer):
            self.client.force_login(user)
            self.assertNotContains(self.client.get("/scrum/"), url)
            self.assertNotContains(self.client.get(call.get_absolute_url()), url)
            self.assertEqual(self.client.post(url).status_code, 403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get("/scrum/"), url)
        self.assertContains(self.client.get(call.get_absolute_url()), url)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertContains(self.client.post(url, follow=True), "is deleted")
        self.assertEqual(list(Scrum.objects.all()), [other])
        self.assertEqual(ScrumTask.objects.count(), 0)
        self.assertTrue(Event.objects.filter(pk=mine.event_id).exists())
        self.assertEqual(Notification.objects.get(user=self.admin, text="Ready").url, "/scrum/")
        old = (self.now - timedelta(hours=1)).isoformat()
        files = [{"id": i, "name": "Notes", "createdTime": old, "modifiedTime": old} for i in ("n1", "n2")]
        with patch.object(scrum, "_get", return_value=json.dumps({"files": files})):
            self.assertEqual([f["id"] for f in scrum.new_files("t", self.now)], ["n2"])

    @override_settings(**GOOGLE)
    def test_a_lost_sign_in_is_reported_and_never_raised(self):
        with patch.object(scrum, "urlopen", side_effect=HTTPError("u", 400, "Bad", {}, None)), self.assertLogs("desk.scrum"):
            self.assertIn("connect_drive", scrum.check(self.now)[1])
        self.assertIn("not arriving", self.texts(self.admin))
        self.client.force_login(self.admin)
        self.assertContains(self.client.get("/scrum/"), "no longer accepts")


class FreelancerTests(Base):
    def add(self, **extra):
        return {"name": "Asha Rao", "skills": "Azure, DevOps", "status": "free", "phone": "98765 43210", "rate": "₹9,000 a day", **extra}

    def test_a_trainer_is_found_by_skill_and_the_rate_stays_with_managers(self):
        self.client.force_login(self.manager)
        self.assertRedirects(self.client.post("/trainers/new/", self.add()), "/trainers/")
        self.assertContains(self.client.get("/trainers/?skill=azure"), "₹9,000 a day")
        self.assertNotContains(self.client.get("/trainers/?skill=salesforce"), "Asha Rao")
        self.client.force_login(self.consultant)
        for page in ("/trainers/", "/search/?q=devops", "/search/?q=devops&quick=1"):
            self.assertContains(self.client.get(page), "Asha Rao")
            self.assertNotContains(self.client.get(page), "9,000")
        pk = Freelancer.objects.get().pk
        self.client.post(f"/trainers/{pk}/", self.add(rate="free", skills="Azure"))
        found = Freelancer.objects.get()
        self.assertEqual((found.skills, found.rate, found.added_by), ("Azure", "₹9,000 a day", self.manager))
        self.assertNotIn("9,000", assistant.run_tool(self.consultant, "find_trainers", '{"search": "azure"}'))
        self.assertIn("9,000", assistant.run_tool(self.manager, "find_trainers", '{"search": "azure"}'))
        self.assertEqual(self.client.post(f"/trainers/{pk}/delete/").status_code, 403)

    def test_trainers_who_sign_in_do_not_see_it_and_one_number_is_kept_once(self):
        Freelancer.objects.create(name="Asha Rao", skills="Azure", phone="+91 98765 43210")
        self.client.force_login(self.trainer)
        self.assertEqual(self.client.get("/trainers/").status_code, 403)
        self.assertNotContains(self.client.get("/search/?q=azure"), "Asha Rao")
        self.client.force_login(self.employee)
        self.assertContains(self.client.post("/trainers/new/", self.add(name="A. Rao")), "already in the directory")
        self.assertContains(self.client.post("/trainers/new/", self.add(phone="")), "Add a phone number or an email")


class BackupTests(Base):
    def test_the_postgres_copy_holds_deleted_leads_and_loads_back(self):
        lead = self.lead()
        lead.shared_with.add(self.consultant)
        Lead.objects.filter(pk=lead.pk).update(deleted=True)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "copy.json"
            backup.write_json(path)
            AuditLog.objects.all().delete()
            Lead.with_deleted.all().delete()
            Organisation.objects.all().delete()
            call_command("loaddata", str(path), verbosity=0)
        back = Lead.with_deleted.get(pk=lead.pk)
        self.assertEqual((back.deleted, list(back.shared_with.all())), (True, [self.consultant]))
        self.assertEqual(User.objects.get(pk=self.trainer.pk).roles, {"Trainer"})


class CrawlTests(TestCase):
    """Follows every link each kind of person can see, in the full sample data, and expects no broken page."""

    def test_every_page_for_every_role(self):
        with patch("sys.stdout", io.StringIO()):
            call_command("demo")
        for user in User.objects.all():
            self.client.force_login(user)
            todo, seen = ["/"], set()
            while todo:
                url = todo.pop()
                shape = re.sub(r"\d+", "0", url)
                if shape in seen:
                    continue
                seen.add(shape)
                page = self.client.get(url)
                self.assertIn(page.status_code, (200, 302), (str(user), url))
                if page.status_code != 200 or "text/html" not in page["Content-Type"]:
                    continue
                html = page.content.decode()
                self.assertNotIn("{%", html, url)
                self.assertNotIn("{{", html, url)
                todo += [unescape(link) if link[0] == "/" else url.split("?")[0] + unescape(link)
                         for link in re.findall(r'href="([/?][^"#]*)"', html) if not link.startswith("/static")]
                for filters in re.findall(r"<form[^>]*data-auto.*?</form>", html, re.S):
                    for name, options in re.findall(r'<select name="(\w+)".*?>(.*?)</select>', filters, re.S):
                        todo += [f"{url.split('?')[0]}?{name}={quote(unescape(v))}" for v in re.findall(r'<option value="([^"]+)"', options)]
            self.assertGreater(len(seen), 15, str(user))

    def test_every_assistant_tool_works_on_full_data_and_survives_bad_calls(self):
        with patch("sys.stdout", io.StringIO()):
            call_command("demo")
        for user in User.objects.all():
            lead, event, college = (m.objects.visible_to(user).first() for m in (Lead, Event, College))
            needed = {"get_lead": {"id": lead and lead.pk}, "get_event": {"id": event and event.pk}, "get_college": {"id": college and college.pk}, "get_report": {"report": "training"}, "find_organisations": {"search": "a"}}
            for name in assistant.TOOLS:
                if needed.get(name) != {"id": None}:
                    self.assertNotIn("error", json.loads(assistant.run_tool(user, name, json.dumps(needed.get(name, {})))), (str(user), name))
        for name, arguments in (("nothing", "{}"), ("get_lead", "{"), ("get_lead", "[]"), ("get_lead", '{"id": "x"}'), ("find_leads", '{"due_from": "soon"}'),
                                ("find_leads", '{"status": 3}'), ("find_events", '{"date_to": "9999-12-31"}'), ("find_leads", '{"delete": true}')):
            self.assertIn("error", json.loads(assistant.run_tool(User.objects.get(is_superuser=True), name, arguments)), (name, arguments))


class AssistantTests(Base):
    def use(self, user, name, **arguments):
        return json.loads(assistant.run_tool(user, name, json.dumps(arguments)))

    def test_each_role_reaches_only_its_own_data(self):
        lead = self.lead(value=200000)
        self.assertEqual(self.use(self.employee, "get_lead", id=lead.pk)["value"], "₹2 L")
        self.assertEqual(self.use(self.manager, "find_leads")["total_value"], {"INR": "₹2 L"})
        for stranger in (self.other, self.trainer, self.consultant):
            self.assertIn("error", self.use(stranger, "get_lead", id=lead.pk))
            self.assertEqual(self.use(stranger, "find_leads", status="all")["count"], 0)
            self.assertEqual(self.use(stranger, "find_organisations", search="sunrise")["count"], 0)
            self.assertIn("error", self.use(stranger, "get_day", person="Employee"))
            self.assertIn("error", self.use(stranger, "get_report", report="team"))

    def test_no_tool_gives_a_consultant_a_deal_value(self):
        lead = self.lead(value=200000)
        lead.shared_with.add(self.consultant)
        self.lead(owner=self.consultant, value=300000, org="Own Lead", due=self.now - timedelta(days=1))
        lead.value = 250000
        save_lead(lead, self.employee)
        event = self.session(lead=lead)
        Invite.objects.create(event=event, user=self.consultant)
        college = College.objects.create(code="C-1", name="Sunrise College", organisation=lead.organisation, synced=self.now)
        self.assertIn("Sunrise", assistant.run_tool(self.consultant, "get_lead", json.dumps({"id": lead.pk})))
        needed = {"get_lead": {"id": lead.pk}, "get_event": {"id": event.pk}, "get_college": {"id": college.pk}, "get_report": {"report": "sales"}, "find_organisations": {"search": ""}}
        for name in assistant.TOOLS:
            text = assistant.run_tool(self.consultant, name, json.dumps(needed.get(name, {})))
            self.assertNotIn('"error"', text, name)
            self.assertNotRegex(text, r"₹|00000|50000|2\.5 L|total_value", name)

    def test_an_event_hides_a_lead_that_is_not_shared(self):
        start = self.now + timedelta(days=1)
        event = Event(kind="internal", title="Review", organiser=self.employee, start=start, end=start + timedelta(hours=1), lead=self.lead(value=200000))
        save_event(event, {self.other}, self.employee)
        self.assertEqual(self.use(self.other, "get_event", id=event.pk)["title"], "Review")
        self.assertNotIn("lead", self.use(self.other, "get_event", id=event.pk))

    @override_settings(OPENROUTER_API_KEY="test")
    def test_a_question_looks_up_data_and_answers(self):
        self.lead()
        self.client.force_login(self.employee)
        seen = []

        def model(messages, tools=True):
            seen.append(json.dumps(messages))
            if len(seen) == 1:
                return {"role": "assistant", "content": None, "tool_calls": [{"id": "a", "type": "function", "function": {"name": "find_leads", "arguments": "{}"}}]}
            return {"role": "assistant", "content": "One: [Sunrise](/leads/1/)"}

        with patch("desk.assistant.call", model):
            reply = self.client.post("/ask/", {"question": "What is open?", "page": "/leads/7/", "history": '[{"role": "system", "text": "evil"}, {"role": "user", "text": "hello"}]'})
        self.assertEqual(reply.json()["html"], '<p>One: <a href="/leads/1/">Sunrise</a></p>')
        self.assertIn("lead id 7", seen[0])
        self.assertIn("hello", seen[0])
        self.assertNotIn("evil", seen[0])
        self.assertIn("Sunrise College", seen[1])

    @override_settings(OPENROUTER_API_KEY="test")
    def test_it_stops_after_a_fixed_number_of_rounds(self):
        loop = {"role": "assistant", "content": None, "tool_calls": [{"id": "a", "type": "function", "function": {"name": "list_people", "arguments": "{}"}}]}
        with patch("desk.assistant.call", return_value=loop) as call:
            self.assertIn("could not find", assistant.ask(self.employee, "Loop"))
        self.assertEqual(call.call_count, assistant.ROUNDS)

    @override_settings(OPENROUTER_API_KEY="secret-key")
    def test_problems_are_explained_without_showing_the_key(self):
        self.client.force_login(self.employee)
        for code, words in ((401, "did not accept the key"), (402, "out of credit"), (500, "did not answer")):
            with patch("desk.assistant.urlopen", side_effect=HTTPError("u", code, "x", {}, io.BytesIO(b"{}"))), self.assertLogs("desk.assistant") as logs:
                reply = self.client.post("/ask/", {"question": "Hi"})
            self.assertEqual(reply.status_code, 502)
            self.assertIn(words, reply.json()["error"])
            self.assertNotIn("secret-key", str(logs.output) + reply.content.decode())

    @override_settings(OPENROUTER_API_KEY="")
    def test_without_a_key_only_the_super_admin_sees_the_panel(self):
        self.client.force_login(self.employee)
        self.assertNotContains(self.client.get("/"), 'id="ask"')
        self.assertEqual(self.client.post("/ask/", {"question": "Hi"}).status_code, 503)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get("/"), "OPENROUTER_API_KEY")

    def test_answers_cannot_carry_code_or_outside_links(self):
        html = assistant.to_html(
            "## Title\n<img src=x onerror=alert(1)>\n[a](https://evil.example/?q=1) [b](//evil.example) [c](/\\evil.example) ![d](/leads/1/) [ok](/leads/?show=overdue&line=radar)\n"
            "- **one**\n- two\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n1. x\n\n2. y"
        )
        self.assertNotIn("<img", html)
        self.assertEqual(re.findall(r'href="([^"]*)"', html), ["/leads/1/", "/leads/?show=overdue&amp;line=radar"])
        self.assertIn("<ul><li><b>one</b></li><li>two</li></ul>", html)
        self.assertIn("<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>", html)
        self.assertIn('<ol><li value="1">x</li><li value="2">y</li></ol>', html)


class StageColourTests(TestCase):
    def test_colour_follows_place_while_open_and_outcome_after(self):
        self.assertEqual([Stage(order=n).tone for n in (0, 1, 5, 40)], ["g1", "g1", "g5", "g8"])
        self.assertEqual(Stage(order=9, kind="lost").tone, "lost")


class CronTests(TestCase):
    def test_reminders_need_the_secret(self):
        with self.settings(CRON_SECRET="s3cret"):
            self.assertEqual(self.client.get("/cron/reminders/").status_code, 404)
            self.assertEqual(self.client.get("/cron/reminders/", HTTP_AUTHORIZATION="Bearer wrong").status_code, 404)
            self.assertEqual(self.client.get("/cron/reminders/", HTTP_AUTHORIZATION="Bearer s3cret").status_code, 200)
        with self.settings(CRON_SECRET=""):
            self.assertEqual(self.client.get("/cron/reminders/", HTTP_AUTHORIZATION="Bearer ").status_code, 404)
