import random
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from desk import colleges, scrum
from desk.models import (
    Activity, AuditLog, Config, Contact, Event, Freelancer, Invite, Lead, Line, Notification, Organisation, Plan, Scrum, Stage, TargetList, User, WeekPlan,
)
from desk.services import complete_event, respond, save_event

PASSWORD = "try-gl-desk"  # sample logins for trying the app on your own computer
PEOPLE = [  # email name, first, last, title, roles, reports to the manager
    ("director", "Divya", "Menon", "Managing Director", ["Director"], False),
    ("manager", "Manish", "Gupta", "Sales Manager", ["Manager"], False),
    ("employee", "Esha", "Pillai", "Business Development", ["Employee"], True),
    ("rohan", "Rohan", "Das", "Business Development", ["Employee"], True),
    ("consultant", "Kabir", "Anand", "Consultant", ["Consultant"], True),
    ("trainer", "Tara", "Joshi", "AI Trainer", ["Trainer"], False),
    ("both", "Bilal", "Sheikh", "Trainer and Consultant", ["Trainer", "Consultant"], True),
]
ORGS = [  # name, type, city, country, line, what is sold, value, currency
    ("Sunrise Engineering College", "College", "Pune", "India", "training", "Agentic AI seminar", 150000, "INR"),
    ("Lakeview Institute", "College", "Nagpur", "India", "training", "Generative AI course", 480000, "INR"),
    ("Hilltop University", "University", "Nashik", "India", "training", "Final-year project support", 320000, "INR"),
    ("Riverside Polytechnic", "College", "Mumbai", "India", "training", "Weekly Python practicals", 210000, "INR"),
    ("Greenfield College", "College", "Hyderabad", "India", "training", "One-day AI seminar", 90000, "INR"),
    ("Coastal Institute", "College", "Kochi", "India", "training", "Data science course", 375000, "INR"),
    ("Maple Business School", "College", "Bengaluru", "India", "training", "AI for managers", 260000, "INR"),
    ("Northgate College", "College", "Indore", "India", "training", "Cloud practicals", 185000, "INR"),
    ("Orbit Retail", "Company", "Dubai", "UAE", "services", "Customer support chatbot", 85000, "AED"),
    ("Desert Media", "Company", "Abu Dhabi", "UAE", "services", "Content tools", 62000, "AED"),
    ("Palm Logistics", "Company", "Riyadh", "Saudi Arabia", "services", "Document automation", 140000, "SAR"),
    ("Najd Schools Group", "Company", "Jeddah", "Saudi Arabia", "services", "Learning assistant", 95000, "SAR"),
    ("Bluebird SaaS", "Company", "Austin", "United States", "services", "Agentic AI workflow", 42000, "USD"),
    ("Evergreen Clinics", "Company", "Chicago", "United States", "services", "Appointment assistant", 30000, "USD"),
    ("City Services Board", "Government", "Pune", "India", "services", "Citizen helpdesk AI", 2400000, "INR"),
    ("Saffron Foods", "Company", "Mumbai", "India", "services", "Demand forecasting", 900000, "INR"),
    ("Vista Publishing", "Company", "Chennai", "India", "services", "Editorial AI tools", 650000, "INR"),
    ("Crestline Institute", "Institute", "Delhi", "India", "radar", "Placement analytics", 400000, "INR"),
    ("Beacon College", "College", "Jaipur", "India", "radar", "Institute seats", 280000, "INR"),
    ("Silver Oak University", "University", "Ahmedabad", "India", "radar", "Placement analytics", 720000, "INR"),
    ("Harbour Training Centre", "Institute", "Sharjah", "UAE", "radar", "Institute seats", 24000, "AED"),
    ("Pinecrest College", "College", "Lucknow", "India", "radar", "Institute seats", 190000, "INR"),
]
CONTACTS = ["Asha Rao", "Dev Nair", "Meera Iyer", "Omar Aziz", "Sara Khan", "Vikram Shah", "Leena Thomas", "Arjun Patil", "Nadia Farouk", "Grace Miller", "Sunil Verma"]
OUTCOMES = {
    "call": ["Spoke to the coordinator, wants a short proposal", "No answer, will try again", "Agreed on a demo next week"],
    "email": ["Sent the programme outline", "Shared two case studies"], "whatsapp": ["Confirmed the visit time"],
    "meeting": ["Discussed scope and budget", "Met the decision maker"], "visit": ["Toured the lab and met the head of department"],
    "demo": ["Demo went well, they asked for pricing"], "proposal": ["Sent the proposal"], "note": ["Budget is decided in the new year"],
}
NEXT = ["Call the coordinator", "Send the revised quote", "Confirm the visit", "Follow up on the proposal", "Share references"]

SCRUM_NOTES = """# Summary
The team reviewed the open proposals and the training calendar. Two colleges asked for new dates, and the Dubai chatbot demo went well.
# Decisions
- Training quotes go out within one working day
- The Lakeview seminar moves to the main hall
# Next steps
- Send the revised quote to Lakeview Institute
- Prepare the lab machines for the Python practicals
- Share the demo recording with Orbit Retail
"""


class Command(BaseCommand):
    help = "Fill an empty database with sample people, leads and events."

    @transaction.atomic
    def handle(self, **options):
        if User.objects.exists():
            raise CommandError("There are already people here. The sample data only goes into an empty database.")
        rng = random.Random(7)
        now = timezone.localtime().replace(minute=0, second=0, microsecond=0)
        people = {"admin": User.objects.create_superuser("admin@example.com", password=PASSWORD, first_name="Admin")}
        for key, first, last, title, roles, in_team in PEOPLE:
            user = User.objects.create_user(
                f"{key}@example.com", password=PASSWORD, first_name=first, last_name=last, designation=title,
                manager=people["manager"] if in_team else None,
            )
            user.groups.set(Group.objects.filter(name__in=roles))
            people[key] = user
        config = Config.load()
        config.aed_rate, config.sar_rate, config.usd_rate = Decimal(24), Decimal(23), Decimal(88)  # made-up sample rates
        config.save()

        owners = [people[k] for k in ("employee", "rohan", "employee", "rohan", "manager", "consultant")]
        zones = {"UAE": "Asia/Dubai", "Saudi Arabia": "Asia/Riyadh", "United States": "America/Chicago"}
        leads = []
        for n, (name, type_, city, country, line, service, value, currency) in enumerate(ORGS * 2):
            org, new = Organisation.objects.get_or_create(name=name, defaults={"type": type_, "city": city, "country": country})
            if new:
                Contact.objects.create(
                    organisation=org, name=CONTACTS[n % len(CONTACTS)], designation=rng.choice(["Principal", "Placement officer", "Head of IT", "Founder"]),
                    phone=f"+91 90000 {10000 + n}", email=f"contact{n}@example.com", timezone=zones.get(country, "Asia/Kolkata"),
                )
            again = n >= len(ORGS)
            stages = list(Stage.objects.filter(line=line, kind="open"))
            created = now - timedelta(days=rng.randint(100, 175) if again else rng.randint(8, 80))
            if again:
                kind = rng.choice(["won", "won", "lost"]) if line == "services" else rng.choice(["lost", "open", "open"])
                stage = Stage.objects.filter(line=line, kind=kind).last()
            else:
                stage = rng.choice(stages[:6])
            lead = Lead(
                organisation=org, contact=org.contacts.first(), line=line, service=service if not again else f"{service}, first phase",
                stage=stage, value=value if not again else value * 6 // 10, currency=currency, owner=owners[n % len(owners)],
                source=rng.choice(["Referral", "Website", "College event", "LinkedIn", "Cold call"]), high_priority=n % 7 == 0,
                expected_close=now.date() + timedelta(days=rng.randint(5, 120)),
            )
            if stage.closed:
                lead.closed_at = created + timedelta(days=rng.randint(20, 90))
                lead.lost_reason = rng.choice(Lead.LostReason.values[:4]) if stage.kind == "lost" else ""
            else:
                lead.next_action = rng.choice(NEXT)
                lead.next_due = now + timedelta(hours=rng.choice([-50, -26, -3, 2, 3, 5, 26, 50, 74, 98, 170]))
            lead.last_activity = lead.closed_at or now - timedelta(days=rng.choice([0, 1, 2, 3, 5, 9, 16]), hours=2)
            lead.full_clean()
            lead.save()
            Lead.objects.filter(pk=lead.pk).update(created=created)
            for _ in range(rng.randint(2, 5)):
                kind = rng.choice(list(OUTCOMES))
                span = int((lead.last_activity - created).total_seconds())
                Activity.objects.create(
                    lead=lead, user=lead.owner, kind=kind, outcome=rng.choice(OUTCOMES[kind]), positive=rng.random() < .3,
                    at=created + timedelta(seconds=rng.randint(0, max(span, 1))),
                )
            passed = [s for s in stages if s.order < stage.order] if stage.kind != "lost" else stages[:rng.randint(2, 5)]
            for before, after in zip(passed, [*passed[1:], stage]):
                change = AuditLog.objects.create(actor=lead.owner, lead=lead, field="stage", before=before.name, after=after.name)
                AuditLog.objects.filter(pk=change.pk).update(at=created + timedelta(days=stages.index(before) + 1))
            leads.append(lead)

        training = [x for x in leads if x.line == Line.TRAINING]
        monday = now - timedelta(days=now.weekday())
        trainers = [people["trainer"], people["both"]]

        def book(kind, title, start, hours, who, organiser, lead, **extra):
            event = Event(kind=kind, title=title, organiser=organiser, start=start, end=start + timedelta(hours=hours), lead=lead, **extra)
            save_event(event, who, organiser)
            return event

        for n, weeks in enumerate([-9, -7, -5, -4, -3, -2, -1]):
            lead, trainer = training[n % len(training)], trainers[n % 2]
            event = book("session", f"{lead.service}, {lead.organisation}", (monday + timedelta(weeks=weeks, days=2)).replace(hour=11), 3, {trainer},
                         people["employee"], lead, trainer=trainer, expected_students=60 + n * 10, mode="in_person", place="Main auditorium")
            respond(event.invites.get(), "accepted")
            event.refresh_from_db()
            complete_event(event, trainer, attendance=50 + n * 9, feedback="Students were engaged and asked for a longer practical session.",
                           issues="The projector needed ten minutes to set up." if n % 3 == 0 else "")
        for n in range(4):
            lead, trainer = training[n], trainers[n % 2]
            event = book("session", f"{lead.service}, {lead.organisation}", (now + timedelta(days=2 + n * 2)).replace(hour=10 + n), 2, {trainer},
                         people["employee"], lead, trainer=trainer, expected_students=80, mode="in_person", place="Seminar hall")
            if n % 2:
                respond(event.invites.get(), "accepted")
        services_leads = [x for x in leads if x.line == Line.SERVICES and not x.stage.closed]
        for n, lead in enumerate(services_leads[:4]):
            event = book("director", f"Proposal review, {lead.organisation}", (now + timedelta(days=1 + n)).replace(hour=15), 1, {people["director"]},
                         lead.owner, lead, questions="Can we offer a pilot at a lower price?")
            if n != 1:
                respond(event.invites.get(), "accepted")
        for n, lead in enumerate(services_leads[4:7]):
            book("client", f"Scope call, {lead.organisation}", (now + timedelta(days=n)).replace(hour=12 + n), 1, set(), lead.owner, lead, place="https://meet.example.com/gl")
        book("leave", "Leave", (now + timedelta(days=4)).replace(hour=0), 23, set(), people["rohan"], None)
        book("task", "Update the brochure", now.replace(hour=17), 0.5, set(), people["employee"], None)

        for key in ("employee", "rohan", "manager", "consultant"):
            week = WeekPlan.objects.create(user=people[key], monday=monday.date(), calls=15, meetings=4, proposals=2)
            week.leads.set([x for x in leads if x.owner == people[key] and not x.stage.closed][:3])
            for back in range(1, 6):
                plan = Plan.objects.create(user=people[key], date=now.date() - timedelta(days=back), evening_update="Good progress on the follow-ups.")
                for text in rng.sample(NEXT, 3):
                    plan.items.create(text=text, status=rng.choice(["done", "done", "dropped"]), reason="No time" if back % 2 else "")
        targets = TargetList.objects.create(name="Colleges to visit this month", assignee=people["employee"], created_by=people["manager"],
                                            created=now - timedelta(days=4), due=now.date() + timedelta(days=12))
        targets.leads.set(training[:6])
        heading = ["1. Unique College ID", "2. College Name", "5. College Category", "13. District", "15. Area / Locality", "19. Geographic Zone",
                   "20. Distance", "29. AI / ML / Data Science Programs", "41. Annual Approved Intake", "41e. AI/ML/DS B.Tech Intake", "S1. Scale pts", "S3. AI pts", "S4. Quality pts"]
        colleges.save(colleges.build([heading, *(
            [f"SAMPLE-{n:04}", f"Sample College {n}", "Engineering & Technology", ["Medchal", "Rangareddy"][n % 2], "Sample Nagar", "Hyderabad Core",
             str(n * 3), "AI & ML" if n % 3 else "None listed (UG)", str(n * 150), str(n % 3 * 120), str(n * 5), "15", "15"] for n in range(1, 9)
        )]), people["admin"])
        for n, (name, skills, city, status, backup) in enumerate([
            ("Anil Kumar", "Azure, DevOps", "Hyderabad", "free", False), ("Priya Nair", "Azure, Cloud", "Bengaluru", "ask", True),
            ("Farhan Ali", "Cyber security, Networking", "Hyderabad", "busy", False), ("Sneha Reddy", "Salesforce", "Pune", "free", False),
            ("Joseph Mathew", "Quantum computing, Python", "Kochi", "ask", False),
        ]):
            Freelancer.objects.create(name=name, skills=skills, city=city, status=status, backup=backup, phone=f"+91 90000 200{n:02}", mode="both",
                                      rate="₹8,000 a day", notes="Recommended by a colleague." if n % 2 else "", added_by=people["manager"])
        Invite.objects.filter(response="pending").update(asked_at=now - timedelta(hours=5))
        Notification.objects.update(email_status="sent", email_detail="Sample data, not really sent")
        today = timezone.localdate()
        for back in (2, 1, 0):
            scrum.import_text(today - timedelta(days=back), SCRUM_NOTES)
        Scrum.objects.filter(date__lt=today).update(status="confirmed")
        call = Scrum.objects.get(date=today - timedelta(days=1))
        scrum.ask(call, call.lines("actions")[0], people["employee"], people["employee"])
        scrum.ask(call, call.lines("actions")[1], people["trainer"], people["manager"])

        self.stdout.write("Sample data is ready. Sign in with one of these emails:")
        for user in people.values():
            self.stdout.write(f"  {user.username}")
        self.stdout.write("The shared sample password is PASSWORD in desk/management/commands/demo.py.")
