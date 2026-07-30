"""
School Scheldue Bot
====================
A Discord bot that manages a weekly school schedule ("scheldue") with three
user roles:

  * Director  - creates/owns the master weekly schedule, approves tickets.
  * Teacher   - views the schedule, can request a class cancellation by
                filing a ticket that the Director must approve.
  * Student   - views the daily schedule, can request a personal change
                (only affecting themselves) by filing a ticket that the
                Director must approve.

Data is stored in a local SQLite database file called "school_scheldue.db".

Requirements:
    pip install -U discord.py aiosqlite

Run:
    export DISCORD_BOT_TOKEN="your-token-here"
    python bot.py
"""

import os
import re
import sqlite3
import asyncio
import logging
from datetime import datetime
from typing import Optional, List

import discord
from discord import app_commands
from discord import user
from discord.ext import commands
import aiosqlite
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

load_dotenv()

DB_PATH = "school_scheldue.db"
TOKEN = os.environ.get("DISCORD_BOT_TOKEN")

print(os.getenv("DISCORD_BOT_TOKEN"))

DAYS_ORDER = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
TIME_RE = re.compile(r"^\s*(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})\s*$")

ROLE_NAMES = {
    "director": "Director",
    "teacher": "Teacher",
    "student": "Student",
    "parent": "Parent"
}



logging.basicConfig(level=logging.INFO)
log = logging.getLogger("scheldue")

intents = discord.Intents.default()
intents.members = True  # needed to assign roles to members

bot = commands.Bot(command_prefix="/", intents=intents)


# ---------------------------------------------------------------------------
# Database layer
# ---------------------------------------------------------------------------

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS user_roles (
                guild_id INTEGER NOT NULL,
                user_id  INTEGER NOT NULL,
                role     TEXT NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS schedule (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id    INTEGER NOT NULL,
                day         TEXT NOT NULL,
                subject     TEXT NOT NULL,
                teacher     TEXT NOT NULL,
                classroom   TEXT NOT NULL,
                start_time  TEXT NOT NULL,
                end_time    TEXT NOT NULL,
                cancelled   INTEGER NOT NULL DEFAULT 0,
                created_by  INTEGER
            );

            CREATE TABLE IF NOT EXISTS tickets (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id        INTEGER NOT NULL,
                requester_id    INTEGER NOT NULL,
                requester_role  TEXT NOT NULL,
                ticket_type     TEXT NOT NULL,   -- 'cancel' or 'change'
                schedule_id     INTEGER NOT NULL,
                reason          TEXT NOT NULL,
                proposal        TEXT,
                status          TEXT NOT NULL DEFAULT 'pending',
                channel_id      INTEGER,
                message_id      INTEGER
            );

            CREATE TABLE IF NOT EXISTS student_overrides (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id     INTEGER NOT NULL,
                student_id   INTEGER NOT NULL,
                schedule_id  INTEGER NOT NULL,
                status       TEXT NOT NULL,     -- 'cancelled' or 'changed'
                note         TEXT
            );

            CREATE TABLE IF NOT EXISTS guild_config (
                guild_id           INTEGER PRIMARY KEY,
                ticket_channel_id  INTEGER,
                director_role_id   INTEGER,
                teacher_role_id    INTEGER,
                student_role_id    INTEGER,
                parent_role_id     INTEGER
            );

            CREATE TABLE IF NOT EXISTS marks(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                student_id TEXT NOT NULL,
                subject TEXT NOT NULL,
                mark INTEGER NOT NULL
            );
        """
        )
        await db.commit()


async def set_user_role(guild_id: int, user_id: int, role: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO user_roles (guild_id, user_id, role) VALUES (?, ?, ?) "
            "ON CONFLICT(guild_id, user_id) DO UPDATE SET role=excluded.role",
            (guild_id, user_id, role),
        )
        await db.commit()


async def get_user_role(guild_id: int, user_id: int) -> Optional[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT role FROM user_roles WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        )
        row = await cur.fetchone()
        return row[0] if row else None


async def get_config(guild_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT ticket_channel_id, director_role_id, teacher_role_id, student_role_id, parent_role_id"
            "FROM guild_config WHERE guild_id=?",
            (guild_id,),
        )
        row = await cur.fetchone()
        if not row:
            return {}
        return {
            "ticket_channel_id": row[0],
            "director_role_id": row[1],
            "teacher_role_id": row[2],
            "student_role_id": row[3],
            "parent_role_id": row[4],
        }


async def upsert_config(guild_id: int, **kwargs):
    existing = await get_config(guild_id)
    merged = {
        "ticket_channel_id": existing.get("ticket_channel_id"),
        "director_role_id": existing.get("director_role_id"),
        "teacher_role_id": existing.get("teacher_role_id"),
        "student_role_id": existing.get("student_role_id"),
        "parent_role_id": existing.get("parent_role_id"),   
    }
    merged.update({k: v for k, v in kwargs.items() if v is not None})
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO guild_config (guild_id, ticket_channel_id, director_role_id, "
            "teacher_role_id, student_role_id) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET "
            "ticket_channel_id=excluded.ticket_channel_id, "
            "director_role_id=excluded.director_role_id, "
            "teacher_role_id=excluded.teacher_role_id, "
            "student_role_id=excluded.student_role_id",
            "parent_role_id=excluded.parent_role_id"
            (
                guild_id,
                merged["ticket_channel_id"],
                merged["director_role_id"],
                merged["teacher_role_id"],
                merged["student_role_id"],
                merged["parent_role_id"]
            ),
        )
        await db.commit()


async def add_schedule_entry(guild_id, day, subject, teacher, classroom, start, end, created_by) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO schedule (guild_id, day, subject, teacher, classroom, start_time, "
            "end_time, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, day, subject, teacher, classroom, start, end, created_by),
        )
        await db.commit()
        return cur.lastrowid


async def get_schedule(guild_id: int, day: Optional[str] = None) -> List[sqlite3.Row]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if day:
            cur = await db.execute(
                "SELECT * FROM schedule WHERE guild_id=? AND day=? ORDER BY start_time ASC",
                (guild_id, day),
            )
        else:
            cur = await db.execute(
                "SELECT * FROM schedule WHERE guild_id=? ORDER BY day, start_time ASC",
                (guild_id,),
            )
        rows = await cur.fetchall()
        if not day:
            rows = sorted(rows, key=lambda r: (DAYS_ORDER.index(r["day"]) if r["day"] in DAYS_ORDER else 99, r["start_time"]))
        return rows

async def add_mark(guild_id: int, student_id: str, subject: str, mark: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO marks (guild_id, student_id, subject, mark) VALUES (?, ?, ?, ?)",
            (guild_id, student_id, subject, mark)
        )
        await db.commit()

async def get_marks(guild_id: int, student_id: str) -> List[sqlite3.Row]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM marks WHERE guild_id=? AND student_id=? ORDER BY subject ASC",
            (guild_id, student_id),
        )
        add = await cur.fetchall()
        return add
async def get_schedule_entry(schedule_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM schedule WHERE id=?", (schedule_id,))
        return await cur.fetchone()


async def set_schedule_cancelled(schedule_id: int, cancelled: bool = True):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE schedule SET cancelled=? WHERE id=?", (1 if cancelled else 0, schedule_id)
        )
        await db.commit()


async def create_ticket(guild_id, requester_id, requester_role, ticket_type, schedule_id, reason, proposal=None) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO tickets (guild_id, requester_id, requester_role, ticket_type, "
            "schedule_id, reason, proposal) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (guild_id, requester_id, requester_role, ticket_type, schedule_id, reason, proposal),
        )
        await db.commit()
        return cur.lastrowid


async def get_ticket(ticket_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,))
        return await cur.fetchone()


async def update_ticket_status(ticket_id: int, status: str, message_id: Optional[int] = None, channel_id: Optional[int] = None):
    async with aiosqlite.connect(DB_PATH) as db:
        if message_id is not None or channel_id is not None:
            await db.execute(
                "UPDATE tickets SET status=?, message_id=COALESCE(?, message_id), "
                "channel_id=COALESCE(?, channel_id) WHERE id=?",
                (status, message_id, channel_id, ticket_id),
            )
        else:
            await db.execute("UPDATE tickets SET status=? WHERE id=?", (status, ticket_id))
        await db.commit()


async def add_student_override(guild_id, student_id, schedule_id, status, note):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO student_overrides (guild_id, student_id, schedule_id, status, note) "
            "VALUES (?, ?, ?, ?, ?)",
            (guild_id, student_id, schedule_id, status, note),
        )
        await db.commit()


async def get_student_overrides(guild_id: int, student_id: int) -> dict:
    """Returns {schedule_id: override_row} for a given student."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM student_overrides WHERE guild_id=? AND student_id=?",
            (guild_id, student_id),
        )
        rows = await cur.fetchall()
        return {r["schedule_id"]: r for r in rows}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def ensure_role(guild: discord.Guild, role_key: str) -> discord.Role:
    """Get or create the Discord role for Director/Teacher/Student."""
    name = ROLE_NAMES[role_key]
    role = discord.utils.get(guild.roles, name=name)
    if role is None:
        role = await guild.create_role(name=name, mentionable=True, reason="Scheldue bot role setup")
    return role


async def is_director(interaction: discord.Interaction) -> bool:
    if interaction.user.guild_permissions.administrator:
        return True
    if interaction.guild.owner_id == interaction.user.id:
        return True
    role = discord.utils.get(interaction.guild.roles, name=ROLE_NAMES["director"])
    if role and role in interaction.user.roles:
        return True
    db_role = await get_user_role(interaction.guild.id, interaction.user.id)
    return db_role == "director"


async def is_teacher(interaction: discord.Interaction) -> bool:
    role = discord.utils.get(interaction.guild.roles, name=ROLE_NAMES["teacher"])
    if role and role in interaction.user.roles:
        return True
    db_role = await get_user_role(interaction.guild.id, interaction.user.id)
    return db_role == "teacher"


async def is_student(interaction: discord.Interaction) -> bool:
    role = discord.utils.get(interaction.guild.roles, name=ROLE_NAMES["student"])
    if role and role in interaction.user.roles:
        return True
    db_role = await get_user_role(interaction.guild.id, interaction.user.id)
    return db_role == "student"

async def is_parent(interaction: discord.Interaction) -> bool:
    role = discord.utils.get(interaction.guild.roles, name=ROLE_NAMES["parent"])
    if role and role in interaction.user.roles:
        return True
    db_role = await get_user_role(interaction.guild.id, interaction.user.id)
    return db_role == "parent"

def format_entry(row) -> str:
    tag = " ~~(CANCELLED)~~" if row["cancelled"] else ""
    return f"`{row['start_time']}-{row['end_time']}` **{row['subject']}** — {row['teacher']} @ {row['classroom']}{tag}"


def today_name() -> str:
    return datetime.now().strftime("%A")


async def get_ticket_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    cfg = await get_config(guild.id)
    channel_id = cfg.get("ticket_channel_id")
    if not channel_id:
        return None
    channel = guild.get_channel(channel_id)
    return channel


async def notify_user(guild: discord.Guild, user_id: int, message: str):
    try:
        member = guild.get_member(user_id) or await guild.fetch_member(user_id)
        await member.send(message)
    except Exception:
        pass  # DMs closed or member gone; fail silently


# ---------------------------------------------------------------------------
# Role selection (onboarding)
# ---------------------------------------------------------------------------

class RoleSelectView(discord.ui.View):
    """Shown to a user connecting to the bot for the first time."""

    def __init__(self):
        super().__init__(timeout=None)

    async def _assign(self, interaction: discord.Interaction, role_key: str):
        guild = interaction.guild
        member = interaction.user

        # Remove the other two managed roles, if present, then add the chosen one.
        managed_roles = [discord.utils.get(guild.roles, name=n) for n in ROLE_NAMES.values()]
        to_remove = [r for r in managed_roles if r and r in member.roles]
        if to_remove:
            await member.remove_roles(*to_remove, reason="Scheldue role re-selection")

        new_role = await ensure_role(guild, role_key)
        await member.add_roles(new_role, reason="Scheldue onboarding")
        await set_user_role(guild.id, member.id, role_key)
        messages = {
                "director": "Use `/addclass` to build the weekly scheldue, and `/scheldue` to view it.",
                "teacher": "Use `/scheldue` to view the schedule and `/cancelclass` to request a cancellation. Use '/addmarks' to add marks to students.",
                "student": "Use `/today` to see today\'s classes and `/requestchange` if you can\'t make one.",
                "parent": "Use `/today` to see today\'s classes and `/requestchange` if your child can\'t make one. View your child\'s marks with `/marks`. ",
            }
        await interaction.response.send_message(f'You are all set! You\'re registered as **{ROLE_NAMES[role_key]}**.\n' + messages[role_key], ephemeral=True)

 
        

    @discord.ui.button(label="Director", emoji="🗂️", style=discord.ButtonStyle.blurple, custom_id="role_director")
    async def director_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._assign(interaction, "director")

    @discord.ui.button(label="Teacher", emoji="📘", style=discord.ButtonStyle.green, custom_id="role_teacher")
    async def teacher_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._assign(interaction, "teacher")

    @discord.ui.button(label="Student", emoji="🎓", style=discord.ButtonStyle.gray, custom_id="role_student")
    async def student_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._assign(interaction, "student")
        
    @discord.ui.button(label="Parent", emoji="👨‍👩‍👧‍👦", style=discord.ButtonStyle.red, custom_id="role_parent")
    async def parent_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._assign(interaction, "parent")

@bot.tree.command(name="register", description="Connect to the school scheldue bot and pick your role.")
async def register(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**Welcome to the School Scheldue Bot!**\nPlease select your role to continue:",
        view=RoleSelectView(),
        ephemeral=True,
    )


# ---------------------------------------------------------------------------
# Director: add a class to the schedule
# ---------------------------------------------------------------------------

class AddClassModal(discord.ui.Modal, title="Add a Class to the Scheldue"):
    day = discord.ui.TextInput(label="Day (Monday-Sunday)", placeholder="Monday", max_length=20)
    subject = discord.ui.TextInput(label="Subject", placeholder="Mathematics", max_length=100)
    teacher = discord.ui.TextInput(label="Teacher", placeholder="Mr. Smith", max_length=100)
    classroom = discord.ui.TextInput(label="Classroom", placeholder="Room 204", max_length=50)
    time_range = discord.ui.TextInput(label="Time (HH:MM-HH:MM)", placeholder="09:00-10:00", max_length=20)

    async def on_submit(self, interaction: discord.Interaction):
        day_input = self.day.value.strip().capitalize()
        if day_input not in DAYS_ORDER:
            await interaction.response.send_message(
                f"'{self.day.value}' isn't a valid day. Use one of: {', '.join(DAYS_ORDER)}.",
                ephemeral=True,
            )
            return

        match = TIME_RE.match(self.time_range.value)
        if not match:
            await interaction.response.send_message(
                "Time must be in `HH:MM-HH:MM` format, e.g. `09:00-10:00`.", ephemeral=True
            )
            return
        start, end = match.group(1), match.group(2)

        await add_schedule_entry(
            interaction.guild.id, day_input, self.subject.value.strip(), self.teacher.value.strip(),
            self.classroom.value.strip(), start, end, interaction.user.id,
        )
        await interaction.response.send_message(
            f"Added to **{day_input}**: `{start}-{end}` **{self.subject.value}** with "
            f"{self.teacher.value} @ {self.classroom.value}.",
            ephemeral=True,
        )


@bot.tree.command(name="addmarks", description="(Teacher) Add a mark to the students.")
@app_commands.describe(
    student = "Select the student:",
    subject = "Select the subject:",
    mark = "enter the mark:"
)
async def addmarks(
    interaction: discord.Interaction,
    student: discord.Member,
    subject: str,
    mark: int 
):
    if not is_teacher(interaction):
        interaction.response.autocomplete.send_message("Only Teachers can add marks.", ephemeral=True)
        return 
    if mark < 0 or mark > 100:
        await interaction.response.send_message("Mark must be between 0 and 100.", ephemeral=True)
        return
    await add_mark(interaction.guild.id, str(student.id), subject, mark)
    await interaction.response.send_message(f"Added mark {mark} for {student.mention} in subject '{subject}'.", ephemeral=True)
    

@bot.tree.command(name="addclass", description="(Director) Add a class to the weekly scheldue.")
async def addclass(interaction: discord.Interaction):
    if not await is_director(interaction):
        await interaction.response.send_message("Only the Director can add classes.", ephemeral=True)
        return
    await interaction.response.send_modal(AddClassModal())


@bot.tree.command(name="removeclass", description="(Director) Permanently remove a class from the scheldue.")
async def removeclass(interaction: discord.Interaction):
    if not await is_director(interaction):
        await interaction.response.send_message("Only the Director can remove classes.", ephemeral=True)
        return
    rows = await get_schedule(interaction.guild.id)
    if not rows:
        await interaction.response.send_message("The scheldue is empty.", ephemeral=True)
        return
    await interaction.response.send_message(
        "Pick a day, then a class to permanently remove:",
        view=DaySelectView(purpose="remove"),
        ephemeral=True,
    )


# ---------------------------------------------------------------------------
# Viewing the schedule
# ---------------------------------------------------------------------------

def build_full_schedule_embed(rows, guild_name: str) -> discord.Embed:
    embed = discord.Embed(
        title=f"📅 {guild_name} — Weekly Scheldue",
        color=discord.Color.blurple(),
    )
    if not rows:
        embed.description = "No classes have been scheduled yet."
        return embed

    by_day = {d: [] for d in DAYS_ORDER}
    for r in rows:
        by_day.setdefault(r["day"], []).append(r)

    for day in DAYS_ORDER:
        entries = by_day.get(day, [])
        if not entries:
            continue
        lines = [format_entry(r) for r in entries]
        embed.add_field(name=day, value="\n".join(lines), inline=False)
    return embed


def build_day_embed(day: str, rows, title_prefix="📌", overrides: Optional[dict] = None) -> discord.Embed:
    embed = discord.Embed(title=f"{title_prefix} Scheldue — {day}", color=discord.Color.green())
    if not rows:
        embed.description = "No classes scheduled for this day."
        return embed
    lines = []
    for r in rows:
        line = format_entry(r)
        if overrides and r["id"] in overrides:
            ov = overrides[r["id"]]
            note = f" — _{ov['note']}_" if ov["note"] else ""
            if ov["status"] == "cancelled":
                line = f"~~{format_entry(r)}~~ 🔸 *personal exception: excused*{note}"
            else:
                line = f"{format_entry(r)} 🔸 *personal exception: changed*{note}"
        lines.append(line)
    embed.description = "\n".join(lines)
    return embed

def build_full_marks_embed(add) -> discord.Embed:
    embed = discord.Embed(
        title=f"📊 Student Marks",
        color=discord.Color.blurple(),
    )
    if not add:
        embed.description = "No marks have been added yet."
        return embed

    by_subject = {}
    for r in add:
        by_subject.setdefault(r["subject"], []).append(r)

    for subject, entries in by_subject.items():
        lines = [f"{r['mark']}" for r in entries]
        embed.add_field(name=subject, value="\n".join(lines), inline=False)
    return embed
    



@bot.tree.command(name="scheldue", description="View the full weekly school scheldue.")
async def scheldue(interaction: discord.Interaction):
    rows = await get_schedule(interaction.guild.id)
    embed = build_full_schedule_embed(rows, interaction.guild.name)
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="marks", description="View the full grades")
@app_commands.describe(student="Select the student to view marks for")
async def marks(interaction: discord.Interaction, student: discord.Member):
    rows = await get_marks(interaction.guild.id, student.id)
    embed = build_full_marks_embed(rows)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="today", description="View today's scheldue (personalized if you're a student).")
async def today(interaction: discord.Interaction):
    day = today_name()
    if day not in DAYS_ORDER:
        await interaction.response.send_message("No school today!", ephemeral=True)
        return
    rows = await get_schedule(interaction.guild.id, day=day)
    overrides = None
    if await is_student(interaction):
        overrides = await get_student_overrides(interaction.guild.id, interaction.user.id)
    embed = build_day_embed(day, rows, overrides=overrides)
    await interaction.response.send_message(embed=embed)


# ---------------------------------------------------------------------------
# Shared: Day -> Class selection flow (used by cancelclass, requestchange, removeclass)
# ---------------------------------------------------------------------------

class DaySelectView(discord.ui.View):
    def __init__(self, purpose: str):
        """purpose: 'cancel' (teacher), 'change' (student), or 'remove' (director)."""
        super().__init__(timeout=120)
        self.purpose = purpose
        self.add_item(DaySelect(purpose))


class DaySelect(discord.ui.Select):
    def __init__(self, purpose: str):
        self.purpose = purpose
        options = [discord.SelectOption(label=d) for d in DAYS_ORDER]
        super().__init__(placeholder="Choose a day...", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        day = self.values[0]
        rows = await get_schedule(interaction.guild.id, day=day)
        rows = [r for r in rows if not r["cancelled"]]
        if not rows:
            await interaction.response.edit_message(content=f"No active classes on {day}.", view=None)
            return
        view = ClassSelectView(self.purpose, rows)
        await interaction.response.edit_message(content=f"Pick the class on **{day}**:", view=view)


class ClassSelectView(discord.ui.View):
    def __init__(self, purpose: str, rows):
        super().__init__(timeout=120)
        self.add_item(ClassSelect(purpose, rows))


class ClassSelect(discord.ui.Select):
    def __init__(self, purpose: str, rows):
        self.purpose = purpose
        self.row_map = {str(r["id"]): r for r in rows}
        options = [
            discord.SelectOption(
                label=f"{r['start_time']}-{r['end_time']} {r['subject']}",
                description=f"{r['teacher']} @ {r['classroom']}",
                value=str(r["id"]),
            )
            for r in rows[:25]
        ]
        super().__init__(placeholder="Choose a class...", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        schedule_id = int(self.values[0])
        row = self.row_map[self.values[0]]

        if self.purpose == "remove":
            await set_schedule_cancelled(schedule_id, True)
            await interaction.response.edit_message(
                content=f"Removed **{row['subject']}** on {row['day']} from the scheldue.", view=None
            )
            return

        await interaction.response.send_modal(TicketReasonModal(self.purpose, schedule_id, row))


class TicketReasonModal(discord.ui.Modal):
    reason = discord.ui.TextInput(
        label="Reason", style=discord.TextStyle.paragraph, placeholder="Why can't you attend/hold this class?",
        max_length=500,
    )
    proposal = discord.ui.TextInput(
        label="Proposed change (optional)", style=discord.TextStyle.paragraph, required=False,
        placeholder="e.g. move to 14:00-15:00, or leave blank to just be excused", max_length=300,
    )

    def __init__(self, purpose: str, schedule_id: int, row):
        title = "Request Class Cancellation" if purpose == "cancel" else "Request Personal Schedule Change"
        super().__init__(title=title)
        self.purpose = purpose
        self.schedule_id = schedule_id
        self.row = row

    async def on_submit(self, interaction: discord.Interaction):
        requester_role = "teacher" if self.purpose == "cancel" else "student" or "parent"
        ticket_type = "cancel" if self.purpose == "cancel" else "change"

        ticket_id = await create_ticket(
            interaction.guild.id, interaction.user.id, requester_role, ticket_type,
            self.schedule_id, self.reason.value.strip(), self.proposal.value.strip() or None,
        )

        channel = await get_ticket_channel(interaction.guild)
        if channel is None:
            await interaction.response.send_message(
                "Ticket saved, but no ticket channel is configured yet. Ask the Director to run "
                "`/setticketchannel` so tickets can be reviewed.",
                ephemeral=True,
            )
            return

        director_role = discord.utils.get(interaction.guild.roles, name=ROLE_NAMES["director"])
        mention = director_role.mention if director_role else "@Director"

        embed = discord.Embed(
            title=f"🎫 Ticket #{ticket_id} — {'Cancellation Request' if ticket_type == 'cancel' else 'Personal Change Request'}",
            color=discord.Color.orange(),
        )
        embed.add_field(name="Requested by", value=interaction.user.mention, inline=True)
        embed.add_field(name="Role", value=requester_role.capitalize(), inline=True)
        embed.add_field(
            name="Class",
            value=f"{self.row['day']} `{self.row['start_time']}-{self.row['end_time']}` "
                  f"**{self.row['subject']}** ({self.row['teacher']} @ {self.row['classroom']})",
            inline=False,
        )
        embed.add_field(name="Reason", value=self.reason.value, inline=False)
        if self.proposal.value:
            embed.add_field(name="Proposed change", value=self.proposal.value, inline=False)
        embed.set_footer(text="Awaiting Director approval")

        msg = await channel.send(content=mention, embed=embed, view=TicketApprovalView(ticket_id))
        await update_ticket_status(ticket_id, "pending", message_id=msg.id, channel_id=channel.id)

        await interaction.response.send_message(
            f"Your ticket (#{ticket_id}) was submitted to {channel.mention} for Director approval.",
            ephemeral=True,
        )


# ---------------------------------------------------------------------------
# Teacher: request class cancellation
# ---------------------------------------------------------------------------

@bot.tree.command(name="cancelclass", description="(Teacher) Request to cancel one of your classes.")
async def cancelclass(interaction: discord.Interaction):
    if not await is_teacher(interaction):
        await interaction.response.send_message("Only Teachers can request a cancellation.", ephemeral=True)
        return
    await interaction.response.send_message(
        "Pick the day of the class you want to cancel:", view=DaySelectView(purpose="cancel"), ephemeral=True
    )


# ---------------------------------------------------------------------------
# Student: request personal change
# ---------------------------------------------------------------------------

@bot.tree.command(name="requestchange", description="(Student/Parent) Request a personal change/exception to a class.")
async def requestchange(interaction: discord.Interaction):
    if not await is_student(interaction):
        await interaction.response.send_message("Only Students or Parents can request a personal change.", ephemeral=True)
        return
    await interaction.response.send_message(
        "Pick the day of the class you'd like a personal exception for:",
        view=DaySelectView(purpose="change"), ephemeral=True,
    )


    
# ---------------------------------------------------------------------------
# Director approval of tickets
# ---------------------------------------------------------------------------

class TicketApprovalView(discord.ui.View):
    def __init__(self, ticket_id: int):
        super().__init__(timeout=None)
        self.ticket_id = ticket_id
        # Encode ticket id in custom_id so the view still works after a bot restart.
        self.approve_btn.custom_id = f"ticket_approve_{ticket_id}"
        self.deny_btn.custom_id = f"ticket_deny_{ticket_id}"

    async def _authorize(self, interaction: discord.Interaction) -> bool:
        if await is_director(interaction):
            return True
        await interaction.response.send_message(
            "Only the Director (owner) can approve or deny tickets.", ephemeral=True
        )
        return False

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success, emoji="✅")
    async def approve_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._authorize(interaction):
            return
        await self._resolve(interaction, approved=True)

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger, emoji="❌")
    async def deny_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._authorize(interaction):
            return
        await self._resolve(interaction, approved=False)

    async def _resolve(self, interaction: discord.Interaction, approved: bool):
        ticket = await get_ticket(self.ticket_id)
        if ticket is None:
            await interaction.response.send_message("This ticket no longer exists.", ephemeral=True)
            return
        if ticket["status"] != "pending":
            await interaction.response.send_message(
                f"This ticket was already **{ticket['status']}**.", ephemeral=True
            )
            return

        row = await get_schedule_entry(ticket["schedule_id"])
        status = "approved" if approved else "denied"

        if approved:
            if ticket["ticket_type"] == "cancel":
                await set_schedule_cancelled(ticket["schedule_id"], True)
                effect_msg = f"The class **{row['subject']}** on {row['day']} is now cancelled for everyone."
            else:  # 'change' -> only affects the requesting student
                override_status = "changed" if ticket["proposal"] else "cancelled"
                await add_student_override(
                    interaction.guild.id, ticket["requester_id"], ticket["schedule_id"],
                    override_status, ticket["proposal"],
                )
                effect_msg = "A personal exception was recorded for that student only."
        else:
            effect_msg = "No changes were made."

        await update_ticket_status(self.ticket_id, status)

        # Update the original embed
        embed = interaction.message.embeds[0]
        embed.color = discord.Color.green() if approved else discord.Color.red()
        embed.set_footer(text=f"{status.capitalize()} by {interaction.user.display_name}")
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(embed=embed, view=self)

        await notify_user(
            interaction.guild, ticket["requester_id"],
            f"Your ticket #{self.ticket_id} regarding **{row['subject']}** on {row['day']} was "
            f"**{status}** by the Director. {effect_msg}",
        )


# ---------------------------------------------------------------------------
# Director/Admin configuration
# ---------------------------------------------------------------------------

@bot.tree.command(name="setticketchannel", description="(Director) Set the channel where tickets are posted.")
@app_commands.describe(channel="The channel tickets and approvals should be posted in")
async def setticketchannel(interaction: discord.Interaction, channel: discord.TextChannel):
    if not await is_director(interaction):
        await interaction.response.send_message("Only the Director can configure this.", ephemeral=True)
        return
    await upsert_config(interaction.guild.id, ticket_channel_id=channel.id)
    await interaction.response.send_message(f"Ticket channel set to {channel.mention}.", ephemeral=True)


@bot.tree.command(name="scheldue_help", description="Show what this bot can do.")
async def scheldue_help(interaction: discord.Interaction):
    embed = discord.Embed(title="School Scheldue Bot — Help", color=discord.Color.blurple())
    embed.add_field(
        name="Everyone",
        value="`/register` — pick your role\n`/scheldue` — view the full week\n`/today` — view today's classes",
        inline=False,
    )
    embed.add_field(
        name="Director",
        value="`/addclass` — add a class\n`/removeclass` — remove a class\n"
              "`/setticketchannel` — set where tickets go\nApprove/deny tickets with the buttons in that channel",
        inline=False,
    )
    embed.add_field(name="Teacher", value="`/cancelclass` — request a cancellation (needs Director approval)", inline=False)
    embed.add_field(name="Student", value="`/requestchange` — request a personal exception (needs Director approval)", inline=False)
    embed.add_field(name="Parent", value="`/requestchange` — request a personal exception (needs Director approval)", inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

@bot.event
async def on_ready():
    await init_db()
    bot.add_view(RoleSelectView())  # persistent view survives restarts
    try:
        synced = await bot.tree.sync()
        log.info("Synced %d application commands.", len(synced))
    except Exception as e:
        log.exception("Command sync failed: %s", e)
    log.info("Logged in as %s (%s)", bot.user, bot.user.id)


def main():
    if not TOKEN:
        raise SystemExit(
            "Set the DISCORD_BOT_TOKEN environment variable before running the bot."
        )
    bot.run(TOKEN)


if __name__ == "__main__":
    main()