import collections
import datetime
import json
import os
import random
import re

import aiohttp
import discord
from discord import app_commands

intents = discord.Intents.default()
intents.message_content = True  # required to read message content in /count_mrps

client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


# Category definitions (resources and attributes)
NON_RESEARCH_GENERAL = ["Food", "Wood", "Stone", "Mounts", "Magic Points"]
GENERAL = ["Food", "Wood", "Stone", "Mounts", "Research", "Magic Points"]
LUXURY = [
    "Narcotics",
    "Spices",
    "Medicinal Herbs",
    "Dyes",
    "Magical Crystals",
    "Gold",
    "Moonstone",
    "Furs",
    "Quintessence",
    "Cocoa",
    "Star Iron",
    "Tea",
]
NON_RESEARCH_GENERAL_PLUS_IRON = NON_RESEARCH_GENERAL + ["Iron"]
ALL = GENERAL + ["Iron"] + LUXURY

DUEL_ATTRIBUTES = ["Cunning", "Prowess", "Strategy"]
ALL_ATTRIBUTES = ["Rulership", "Cunning", "Charisma", "Prowess", "Magic", "Strategy"]

CATEGORIES = {
    "nrg_iron": NON_RESEARCH_GENERAL_PLUS_IRON,
    "nrg": NON_RESEARCH_GENERAL,
    "general": GENERAL,
    "luxury": LUXURY,
    "all": ALL,
    "attr_duel": DUEL_ATTRIBUTES,
    "attr_all": ALL_ATTRIBUTES,
}


# MRP stat-block counting configuration
# Any text channel whose name starts with this prefix is scanned.
MRP_CHANNEL_PREFIX = "mech-rp-"
STAT_BLOCK_WORDS = ["Rulership", "Cunning", "Charisma", "Prowess", "Magic", "Strategy"]
# Matches session-start markers like "start of rp for session" and
# "START OF SESSION 82" (any trailing number, case-insensitive).
SESSION_START_PATTERN = re.compile(r"start of (?:rp for )?session", re.IGNORECASE)
# Same marker, but capturing the session number (e.g. "START OF SESSION 82").
NUMBERED_SESSION_START_PATTERN = re.compile(
    r"start of (?:rp for )?session\s*#?\s*(\d+)", re.IGNORECASE
)
# /start-next-session only posts in channels active within this many days.
ACTIVE_CHANNEL_DAYS = 30
# ...and only if the previous session marker is at least this many days old.
MIN_DAYS_BETWEEN_SESSIONS = 7
# /start-next-session also posts in every text channel whose name ends with this.
LOG_CHANNEL_SUFFIX = "log"

HELLO_ENDPOINT = "https://pathofages.com/api/hello"

# Character titles by tier, loaded from titles.json (built from the PoA sheet)
TITLES_PATH = os.path.join(os.path.dirname(__file__), "titles.json")
with open(TITLES_PATH, encoding="utf-8") as _titles_file:
    TITLES = json.load(_titles_file)

STAT_BLOCK_PATTERNS = [
    re.compile(rf"\b{re.escape(w)}\b", re.IGNORECASE) for w in STAT_BLOCK_WORDS
]


def is_stat_block(content: str) -> bool:
    return all(p.search(content) for p in STAT_BLOCK_PATTERNS)


def previous_session_by_vote(numbers):
    """Return (winning_number, its_votes, total_votes), or None if no votes.

    The most common number wins; a tie goes to the highest tied number.
    """
    counts = collections.Counter(numbers)
    if not counts:
        return None
    winner, votes = max(counts.items(), key=lambda item: (item[1], item[0]))
    return winner, votes, sum(counts.values())


@client.event
async def on_ready():
    print(f"Logged in as {client.user} (id: {client.user.id})")
    await tree.sync()


@tree.command(name="random", description="Pick a random resource or attribute")
@app_commands.choices(
    category=[
        app_commands.Choice(
            name="Resources: Non-Research General + Iron", value="nrg_iron"
        ),
        app_commands.Choice(name="Resources: Non-Research General", value="nrg"),
        app_commands.Choice(name="Resources: General", value="general"),
        app_commands.Choice(name="Resources: Luxury", value="luxury"),
        app_commands.Choice(name="Resources: All", value="all"),
        app_commands.Choice(name="Attribute: Duel", value="attr_duel"),
        app_commands.Choice(name="Attribute: All", value="attr_all"),
    ]
)
@app_commands.describe(amount="How many resources to roll (1-100, default 1)")
async def random_command(
    interaction: discord.Interaction,
    category: app_commands.Choice[str],
    amount: app_commands.Range[int, 1, 100] = 1,
):
    resources = CATEGORIES[category.value]
    rolls = random.choices(resources, k=amount)
    counts = collections.Counter(rolls)
    parts = [
        f"{count} {name}"
        for name, count in sorted(
            counts.items(), key=lambda item: resources.index(item[0])
        )
    ]
    await interaction.response.send_message("; ".join(parts))


@tree.command(
    name="count_mrps",
    description="Count stat-block messages since the last session start in the mech-rp channels",
)
async def count_mrps(interaction: discord.Interaction):
    await interaction.response.defer()

    if interaction.guild is None:
        await interaction.followup.send("This command can only be used in a server.")
        return

    channels = sorted(
        (
            c
            for c in interaction.guild.text_channels
            if c.name.startswith(MRP_CHANNEL_PREFIX)
        ),
        key=lambda c: c.name,
    )
    if not channels:
        await interaction.followup.send(
            f"No channels found starting with '{MRP_CHANNEL_PREFIX}'."
        )
        return

    lines = ["**Stat-block messages since last session start:**"]
    total = 0

    for channel in channels:
        name = channel.name
        count = 0
        marker_found = False
        try:
            async for message in channel.history(limit=None):
                if SESSION_START_PATTERN.search(message.content):
                    marker_found = True
                    break
                if is_stat_block(message.content):
                    count += 1
        except discord.Forbidden:
            lines.append(f"  {name}: no access")
            continue

        total += count
        if marker_found:
            lines.append(f"  {name}: {count}")
        else:
            lines.append(f"  {name}: {count} (no session marker — whole history)")

    lines.append(f"Total: {total}")
    await interaction.followup.send("\n".join(lines))


@tree.command(
    name="count_mrp_threads",
    description="Count threads created since the last session start in the mech-rp channels",
)
async def count_mrp_threads(interaction: discord.Interaction):
    await interaction.response.defer()

    if interaction.guild is None:
        await interaction.followup.send("This command can only be used in a server.")
        return

    channels = sorted(
        (
            c
            for c in interaction.guild.text_channels
            if c.name.startswith(MRP_CHANNEL_PREFIX)
        ),
        key=lambda c: c.name,
    )
    if not channels:
        await interaction.followup.send(
            f"No channels found starting with '{MRP_CHANNEL_PREFIX}'."
        )
        return

    lines = ["**Threads since last session start:**"]
    total = 0

    for channel in channels:
        name = channel.name
        try:
            # Timestamp of the most recent session-start message (history is
            # newest-first, so the first match is the most recent one).
            marker_time = None
            async for message in channel.history(limit=None):
                if SESSION_START_PATTERN.search(message.content):
                    marker_time = message.created_at
                    break

            # Collect active + archived threads, de-duplicated by id.
            threads = {t.id: t for t in channel.threads}
            async for thread in channel.archived_threads(limit=None):
                threads[thread.id] = thread

            if marker_time is None:
                count = len(threads)
            else:
                count = sum(
                    1
                    for t in threads.values()
                    if t.created_at is not None and t.created_at > marker_time
                )
        except discord.Forbidden:
            lines.append(f"  {name}: no access")
            continue

        total += count
        if marker_time is not None:
            lines.append(f"  {name}: {count}")
        else:
            lines.append(f"  {name}: {count} (no session marker — all threads)")

    lines.append(f"Total: {total}")
    await interaction.followup.send("\n".join(lines))


@tree.command(
    name="start-next-session",
    description="Post the next numbered START OF SESSION message in active mech-rp channels and log channels",
)
async def start_next_session(interaction: discord.Interaction):
    await interaction.response.defer()

    if interaction.guild is None:
        await interaction.followup.send("This command can only be used in a server.")
        return

    mrp_channels = sorted(
        (
            c
            for c in interaction.guild.text_channels
            if c.name.startswith(MRP_CHANNEL_PREFIX)
        ),
        key=lambda c: c.name,
    )
    if not mrp_channels:
        await interaction.followup.send(
            f"No channels found starting with '{MRP_CHANNEL_PREFIX}'."
        )
        return

    # Log channels also get the message, but don't vote on the session number
    # and are posted to whether or not they have been active recently.
    log_channels = sorted(
        (
            c
            for c in interaction.guild.text_channels
            if c.name.endswith(LOG_CHANNEL_SUFFIX)
        ),
        key=lambda c: c.name,
    )
    channels = mrp_channels + [c for c in log_channels if c not in mrp_channels]

    now = discord.utils.utcnow()
    cutoff = now - datetime.timedelta(days=ACTIVE_CHANNEL_DAYS)
    recent_session_cutoff = now - datetime.timedelta(days=MIN_DAYS_BETWEEN_SESSIONS)

    # Pass 1: for each channel, note whether it is active and find its most
    # recent numbered session-start marker (newest-first).
    info = {}  # channel -> (active, marker_number, marker_time)
    no_access = []
    for channel in channels:
        try:
            latest = [m async for m in channel.history(limit=1)]
            active = bool(latest) and latest[0].created_at >= cutoff

            if channel in mrp_channels:
                # mech-rp channels vote, so search their whole history.
                history = channel.history(limit=None)
            else:
                # Log channels don't vote; they only need the duplicate check,
                # which looks at the last MIN_DAYS_BETWEEN_SESSIONS days.
                history = channel.history(
                    limit=None, after=recent_session_cutoff, oldest_first=False
                )

            number = None
            marker_time = None
            async for message in history:
                match = NUMBERED_SESSION_START_PATTERN.search(message.content)
                if match:
                    number = int(match.group(1))
                    marker_time = message.created_at
                    break
        except discord.Forbidden:
            no_access.append(channel)
            continue
        info[channel] = (active, number, marker_time)

    # The previous session number is decided by majority vote among every
    # mech-rp channel that has a numbered marker (active or not).
    vote = previous_session_by_vote(
        info[c][1] for c in mrp_channels if c in info and info[c][1] is not None
    )
    if vote is None:
        await interaction.followup.send(
            "No numbered START OF SESSION message found in any "
            f"'{MRP_CHANNEL_PREFIX}' channel, so there's no session number to continue from."
        )
        return

    previous, votes, voters = vote
    next_number = previous + 1
    lines = [
        f"**Start of session {next_number}** "
        f"(previous session {previous}: {votes} of {voters} channels agree)"
    ]

    # Pass 2: post the next session number in each eligible channel.
    for channel in channels:
        name = channel.name
        if channel in no_access:
            lines.append(f"  {name}: no access")
            continue

        active, number, marker_time = info[channel]
        if not active and channel not in log_channels:
            lines.append(f"  {name}: skipped (inactive {ACTIVE_CHANNEL_DAYS}+ days)")
            continue
        if number is not None and number >= next_number:
            lines.append(f"  {name}: skipped (already at session {number})")
            continue
        if marker_time is not None and marker_time > recent_session_cutoff:
            lines.append(
                f"  {name}: skipped (session {number} started within "
                f"{MIN_DAYS_BETWEEN_SESSIONS} days)"
            )
            continue

        try:
            await channel.send(f"START OF SESSION {next_number}")
        except discord.Forbidden:
            lines.append(f"  {name}: no permission to post")
            continue
        lines.append(f"  {name}: posted session {next_number}")

    await interaction.followup.send("\n".join(lines))


@tree.command(name="hello",description="Call the Path of Ages hello API and return its response")
async def hello(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(HELLO_ENDPOINT, json={"message": "Hello"}) as resp:
                data = await resp.json()
                if resp.status == 200:
                    await interaction.followup.send(data.get("message", str(data)))
                else:
                    error = data.get("error", f"Request failed with status {resp.status}")
                    await interaction.followup.send(f"Error: {error}")
    except aiohttp.ClientError as exc:
        await interaction.followup.send(f"Error contacting the API: {exc}")


@tree.command(name="title", description="Roll a random character title of a given tier")
@app_commands.choices(
    tier=[
        app_commands.Choice(name="Tier 1", value="1"),
        app_commands.Choice(name="Tier 2", value="2"),
        app_commands.Choice(name="Tier 3", value="3"),
        app_commands.Choice(name="Tier -1", value="-1"),
        app_commands.Choice(name="Tier -2", value="-2"),
        app_commands.Choice(name="Tier -3", value="-3"),
    ]
)
async def title(interaction: discord.Interaction, tier: app_commands.Choice[str]):
    entries = TITLES.get(tier.value, [])
    if not entries:
        await interaction.response.send_message(f"No titles found for {tier.name}.")
        return
    chosen = random.choice(entries)
    effect = chosen["effect"] or "—"
    await interaction.response.send_message(f"**{chosen['name']}** — {effect}")


if __name__ == "__main__":
    token = os.environ["DISCORD_BOT_TOKEN"]
    client.run(token)
