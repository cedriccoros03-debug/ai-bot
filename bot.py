import os
import re
import io
import json
import time
import sqlite3
import asyncio
import base64
import zipfile
import logging
from datetime import timedelta
from collections import defaultdict, deque

import discord
from discord.ext import commands
from dotenv import load_dotenv

from openai import OpenAI
from anthropic import Anthropic
from google import genai
from google.genai import types

load_dotenv()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("sz-ai-admin")

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
OWNER_USER_ID = int(os.getenv("OWNER_USER_ID", "0") or 0)

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-6")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-latest")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

ALLOWED_LINK_DOMAINS = {
    x.strip().lower()
    for x in os.getenv("ALLOWED_LINK_DOMAINS", "").split(",")
    if x.strip()
}

LOG_CHANNEL_NAME = os.getenv(
    "LOG_CHANNEL_NAME", "moderation-logs"
)

DATABASE = os.getenv("DATABASE_PATH", "sz_agent.sqlite3")
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_HISTORY_MESSAGES = 12
USER_COOLDOWN_SECONDS = 8
MAX_WEBSITE_FILES = 20

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    help_command=None
)

openai_client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None
claude_client = Anthropic(api_key=ANTHROPIC_API_KEY) if ANTHROPIC_API_KEY else None
gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

history = defaultdict(lambda: deque(maxlen=MAX_HISTORY_MESSAGES))
last_request = {}
db_lock = asyncio.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS warnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    moderator_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_warnings_member
ON warnings(guild_id, user_id);
"""

def db_connect():
    con = sqlite3.connect(DATABASE)
    con.executescript(SCHEMA)
    return con


db_connect().close()


def is_owner(user):
    return OWNER_USER_ID != 0 and user.id == OWNER_USER_ID


def is_link_allowed(url):
    domain_match = re.search(
        r"https?://([^/\s:?#]+)",
        url,
        re.I
    )

    if not domain_match:
        return False

    domain = domain_match.group(1).lower().removeprefix("www.")

    return any(
        domain == d or domain.endswith("." + d)
        for d in ALLOWED_LINK_DOMAINS
    )


URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s<>()]+",
    re.I
)

INVITE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?"
    r"(?:discord\.gg|discord\.com/invite|discordapp\.com/invite)/"
    r"[A-Za-z0-9-]+",
    re.I
)

BAD_WORDS = {
    w.strip().lower()
    for w in os.getenv("BAD_WORDS", "").split(",")
    if w.strip()
}


async def log_public(guild, message):
    channel = discord.utils.get(
        guild.text_channels,
        name=LOG_CHANNEL_NAME
    )

    if channel:
        try:
            await channel.send(
                message,
                allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            log.exception("Could not write moderation log")


async def warning_count(guild_id, user_id):
    async with db_lock:
        with db_connect() as con:
            row = con.execute(
                """
                SELECT COUNT(*)
                FROM warnings
                WHERE guild_id=? AND user_id=?
                """,
                (guild_id, user_id)
            ).fetchone()

            return int(row[0])


async def add_warning(guild, member, moderator, reason):
    async with db_lock:
        with db_connect() as con:
            con.execute(
                """
                INSERT INTO warnings
                (guild_id, user_id, moderator_id, reason, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    guild.id,
                    member.id,
                    moderator.id,
                    reason[:800],
                    int(time.time())
                )
            )

            count = con.execute(
                """
                SELECT COUNT(*)
                FROM warnings
                WHERE guild_id=? AND user_id=?
                """,
                (guild.id, member.id)
            ).fetchone()[0]

    await log_public(
        guild,
        f"⚠️ **Warning {count}/4** | {member.mention} "
        f"| Reason: {discord.utils.escape_markdown(reason[:700])}"
    )

    if count == 4:
        me = guild.me

        if (
            member.id == guild.owner_id
            or member == me
            or not me.guild_permissions.moderate_members
        ):
            await log_public(
                guild,
                f"⚠️ {member.mention} reached 4 warnings, "
                "but timeout is unavailable."
            )

        elif member.top_role >= me.top_role:
            await log_public(
                guild,
                f"⚠️ Cannot timeout {member.mention}: "
                "role hierarchy restriction."
            )

        else:
            try:
                await member.timeout(
                    timedelta(hours=24),
                    reason="Automatic timeout: reached 4 warnings"
                )

                await log_public(
                    guild,
                    f"🔇 {member.mention} received an automatic "
                    "**24-hour timeout** after reaching 4 warnings."
                )

            except discord.Forbidden:
                await log_public(
                    guild,
                    f"⚠️ Could not timeout {member.mention}. "
                    "Check bot permissions."
                )

    return count


def provider_order(prompt, has_image=False):
    p = prompt.lower()

    if has_image:
        return ["gemini", "openai", "claude"]

    if any(x in p for x in (
        "code", "python", "javascript",
        "html", "css", "debug", "website", "program"
    )):
        return ["claude", "openai", "gemini"]

    return ["openai", "claude", "gemini"]


def make_image_data_url(image_bytes, content_type):
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return f"data:{content_type};base64,{encoded}"


def call_openai(
    prompt,
    image_bytes=None,
    content_type="image/png",
    system=None
):
    if not openai_client:
        raise RuntimeError("OPENAI_API_KEY is not configured")

    content = [{"type": "text", "text": prompt}]

    if image_bytes:
        content.append({
            "type": "image_url",
            "image_url": {
                "url": make_image_data_url(
                    image_bytes,
                    content_type
                )
            }
        })

    result = openai_client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=[
            {
                "role": "system",
                "content": system or "You are SZ AI. Be helpful and accurate."
            },
            {
                "role": "user",
                "content": content
            }
        ],
        max_tokens=5000
    )

    return result.choices[0].message.content or ""


def call_claude(
    prompt,
    image_bytes=None,
    content_type="image/png",
    system=None
):
    if not claude_client:
        raise RuntimeError("ANTHROPIC_API_KEY is not configured")

    content = [{"type": "text", "text": prompt}]

    if image_bytes:
        media_type = (
            content_type
            if content_type in (
                "image/jpeg", "image/png",
                "image/gif", "image/webp"
            )
            else "image/png"
        )

        content.insert(0, {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": base64.b64encode(
                    image_bytes
                ).decode("ascii")
            }
        })

    result = claude_client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=5000,
        system=system or "You are SZ AI. Be helpful and accurate.",
        messages=[
            {
                "role": "user",
                "content": content
            }
        ]
    )

    return "".join(
        block.text
        for block in result.content
        if getattr(block, "type", "") == "text"
    )
def call_gemini(prompt, image_bytes=None, content_type="image/png", system=None):
    if not gemini_client:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    parts = [prompt]

    if image_bytes:
        parts.append(
            types.Part.from_bytes(
                data=image_bytes,
                mime_type=content_type
            )
        )

    result = gemini_client.models.generate_content(
        model=GEMINI_MODEL,
        contents=parts,
        config=types.GenerateContentConfig(
            system_instruction=system or (
                "You are SZ AI, a helpful assistant. "
                "Be accurate and state uncertainty."
            ),
            max_output_tokens=5000
        )
    )

    return result.text or ""


async def ask_ai(
    prompt,
    image_bytes=None,
    content_type="image/png",
    system=None
):
    providers = {
        "openai": call_openai,
        "claude": call_claude,
        "gemini": call_gemini
    }

    errors = []

    for name in provider_order(prompt, image_bytes is not None):
        fn = providers[name]

        configured = {
            "openai": openai_client is not None,
            "claude": claude_client is not None,
            "gemini": gemini_client is not None
        }[name]

        if not configured:
            continue

        try:
            answer = await asyncio.to_thread(
                fn,
                prompt,
                image_bytes,
                content_type,
                system
            )

            if answer.strip():
                return answer, name

        except Exception as exc:
            log.warning("%s provider failed: %s", name, exc)
            errors.append(f"{name}: {str(exc)[:180]}")

    if not any((openai_client, claude_client, gemini_client)):
        return (
            "Wala pang AI provider na naka-configure. "
            "Ilagay ang kahit isang API key sa Railway Variables.",
            "none"
        )

    return (
        "Hindi makasagot ang configured AI providers ngayon. "
        "Suriin ang model name, API key, billing at provider access. "
        + " | ".join(errors),
        "none"
    )


def clean_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    return text


async def make_website_zip(
    prompt,
    image_bytes=None,
    content_type="image/png"
):
    instruction = """
Create a complete, polished, responsive website project from the user's request.

If a reference image is attached, reproduce its visual layout and style
as closely as practical, but do not impersonate a real service or copy
protected logos/branding.

Use a clearly fictional brand for wallet/payment demos.
Do not create credential, OTP, card or payment collection flows.

Return ONLY valid JSON with this shape:
{"files":[{"path":"index.html","content":"..."}]}

Include complete HTML/CSS/JS, preferably in index.html unless
separate files materially help.

Do not include more than 20 files.
Never include executable server commands or secrets.
"""

    answer, provider = await ask_ai(
        instruction + "\nUSER REQUEST:\n" + prompt,
        image_bytes=image_bytes,
        content_type=content_type,
        system="You are an expert front-end engineer. Return valid JSON only."
    )

    if provider == "none":
        raise RuntimeError(answer)

    try:
        data = json.loads(clean_json(answer))
        files = data.get("files", [])

    except Exception as exc:
        raise RuntimeError(
            "Hindi valid project JSON ang naibalik ng AI. "
            "Subukan ulit gamit ang mas maikling request."
        ) from exc

    if not files or len(files) > MAX_WEBSITE_FILES:
        raise RuntimeError(
            "Walang valid files ang project o lumampas ito sa file limit."
        )

    memory_file = io.BytesIO()

    with zipfile.ZipFile(
        memory_file,
        "w",
        zipfile.ZIP_DEFLATED
    ) as zf:

        for item in files:
            path = str(
                item.get("path", "")
            ).replace("\\", "/").lstrip("/")

            content = item.get("content", "")

            if (
                not path
                or ".." in path.split("/")
                or not isinstance(content, str)
            ):
                continue

            zf.writestr(path, content)

    memory_file.seek(0)

    return (
        memory_file,
        provider,
        [x.get("path", "") for x in files]
    )


async def owner_only(interaction):
    if OWNER_USER_ID == 0:
        await interaction.response.send_message(
            "Hindi pa naka-set ang OWNER_USER_ID sa Railway Variables. "
            "I-set muna ang Discord numeric User ID mo.",
            ephemeral=True
        )
        return False

    if not is_owner(interaction.user):
        await interaction.response.send_message(
            "Owner-only command ito.",
            ephemeral=True
        )
        return False

    return True


@bot.event
async def on_ready():
    try:
        synced = await bot.tree.sync()
        log.info("Synced %s slash commands", len(synced))

    except Exception:
        log.exception("Slash command sync failed")

    log.info("SZ AI ADMIN online as %s", bot.user)


@bot.event
async def on_message(message):
    if message.author.bot or not message.guild:
        return

    # Automatic link and profanity moderation.
    text = message.content or ""
    urls = URL_RE.findall(text)

    has_blocked_link = any(
        (INVITE_RE.search(url) is not None)
        or (
            url.lower().startswith(("http://", "https://"))
            and not is_link_allowed(url)
        )
        or url.lower().startswith("www.")
        for url in urls
    )

    words = re.findall(r"[a-zA-Z0-9_]+", text.lower())
    has_bad_word = bool(BAD_WORDS.intersection(words))

    if has_blocked_link or has_bad_word:
        reason = (
            "Bawal na link"
            if has_blocked_link
            else "Bawal na salita"
        )

        try:
            await message.delete()

        except discord.Forbidden:
            pass

        await add_warning(
            message.guild,
            message.author,
            bot.user,
            reason,
            message.channel
        )

        return

    # Respond to bot mentions.
    if bot.user in message.mentions:
        now = time.time()
        key = (message.guild.id, message.author.id)

        if now - last_request.get(key, 0) < USER_COOLDOWN_SECONDS:
            await message.reply(
                "Sandali lang—may short cooldown ang AI para maiwasan ang spam.",
                mention_author=False
            )
            return

        last_request[key] = now

        prompt = re.sub(
            r"<@!?\d+>",
            "",
            text
        ).strip()

        image_bytes = None
        content_type = "image/png"

        for attachment in message.attachments:
            if (
                attachment.content_type
                and attachment.content_type.startswith("image/")
            ):
                if attachment.size > MAX_ATTACHMENT_BYTES:
                    await message.reply(
                        "Masyadong malaki ang image. Maximum 8 MB.",
                        mention_author=False
                    )
                    return

                image_bytes = await attachment.read()
                content_type = attachment.content_type
                break

        if not prompt and image_bytes:
            prompt = (
                "Describe this reference image and help recreate "
                "its website design."
            )

        if not prompt:
            prompt = "Hello! How can I help?"

        hist_key = (message.guild.id, message.author.id)

        previous = "\n".join(
            f"{role}: {content}"
            for role, content in history[hist_key]
        )

        full_prompt = (
            f"Recent conversation:\n{previous}\n\n"
            if previous else ""
        ) + prompt

        try:
            async with message.channel.typing():
                answer, provider = await ask_ai(
                    full_prompt,
                    image_bytes,
                    content_type
                )

            history[hist_key].append(
                ("User", prompt[:1500])
            )

            history[hist_key].append(
                ("SZ AI", answer[:3000])
            )

            prefix = f"🧠 **SZ AI · {provider.upper()}**\n"

            for start in range(0, len(answer), 1800):
                await message.reply(
                    (prefix if start == 0 else "")
                    + answer[start:start + 1800],
                    mention_author=False
                )

        except Exception:
            log.exception("Mention response failed")

            await message.reply(
                "May error sa AI request. Pakisuri ang API keys at model settings.",
                mention_author=False
            )

    await bot.process_commands(message)
@bot.tree.command(name="help", description="Ipakita ang mga SZ AI command")
async def help_command(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**SZ AI ADMIN COMMANDS**\n"
        "Public: `/warnings`, `/website`, `/help`\n"
        "Owner-only: `/warn`, `/kick`, `/ban`, `/timeout`, `/lock`, "
        "`/unlock`, `/create_channel`, `/allow_send`, `/deny_send`, `/clear`.\n"
        "I-mention ang bot para magtanong. I-mention ito at mag-attach "
        "ng screenshot para gumawa ng website mula sa reference.",
        ephemeral=False
    )


@bot.tree.command(
    name="warnings",
    description="Tingnan ang public warning history ng member"
)
async def warnings_command(
    interaction: discord.Interaction,
    member: discord.Member
):
    async with db_lock:
        with db_connect() as con:
            rows = con.execute(
                "SELECT reason, moderator_id, created_at FROM warnings "
                "WHERE guild_id=? AND user_id=? "
                "ORDER BY id DESC LIMIT 15",
                (interaction.guild.id, member.id)
            ).fetchall()

    count = await warning_count(interaction.guild.id, member.id)

    if not rows:
        await interaction.response.send_message(
            f"✅ Walang warning si {member.mention}.",
            ephemeral=False
        )
        return

    lines = [
        f"**{i}.** {reason} — <@{mod_id}> — <t:{created}:R>"
        for i, (reason, mod_id, created) in enumerate(rows, 1)
    ]

    await interaction.response.send_message(
        f"**Warning history: {member.mention} — {count} total**\n"
        + "\n".join(lines),
        ephemeral=False,
        allowed_mentions=discord.AllowedMentions.none()
    )


@bot.tree.command(
    name="warn",
    description="Bigyan ng public warning ang member (owner only)"
)
async def warn_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str
):
    if not await owner_only(interaction):
        return

    await interaction.response.send_message(
        "Warning recorded.",
        ephemeral=True
    )

    count = await add_warning(
        interaction.guild,
        member,
        interaction.user,
        reason
    )

    await interaction.channel.send(
        f"⚠️ {member.mention} received warning **{count}/4**. "
        f"Reason: {reason}"
    )


@bot.tree.command(
    name="kick",
    description="I-kick ang member (owner only)"
)
async def kick_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await owner_only(interaction):
        return

    await interaction.response.send_message(
        f"Kick for {member.mention} is disabled in this starter build. "
        "Use Discord's native moderation for now.",
        ephemeral=False
    )


@bot.tree.command(
    name="ban",
    description="I-ban ang member (owner only)"
)
async def ban_command(
    interaction: discord.Interaction,
    member: discord.Member,
    reason: str = "No reason provided"
):
    if not await owner_only(interaction):
        return

    await interaction.response.send_message(
        "Ban command is disabled in this starter build; "
        "use Discord's native moderation for now.",
        ephemeral=True
    )


@bot.tree.command(
    name="timeout",
    description="I-timeout ang member (owner only)"
)
async def timeout_command(
    interaction: discord.Interaction,
    member: discord.Member,
    minutes: int,
    reason: str = "No reason provided"
):
    if not await owner_only(interaction):
        return

    if minutes < 1 or minutes > 40320:
        await interaction.response.send_message(
            "Minutes must be from 1 to 40320.",
            ephemeral=True
        )
        return

    if (
        member == interaction.guild.me
        or member.id == interaction.guild.owner_id
        or member.top_role >= interaction.guild.me.top_role
    ):
        await interaction.response.send_message(
            "Hindi puwedeng i-timeout ang member dahil sa role hierarchy.",
            ephemeral=True
        )
        return

    await member.timeout(
        timedelta(minutes=minutes),
        reason=reason
    )

    await interaction.response.send_message(
        f"🔇 {member.mention} timed out for {minutes} minutes. "
        f"Reason: {reason}",
        ephemeral=False
    )


@bot.tree.command(
    name="lock",
    description="I-lock ang kasalukuyang channel (owner only)"
)
async def lock_command(interaction: discord.Interaction):
    if not await owner_only(interaction):
        return

    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )

    overwrite.send_messages = False

    await interaction.channel.set_permissions(
        interaction.guild.default_role,
        overwrite=overwrite,
        reason="Owner requested channel lock"
    )

    await interaction.response.send_message(
        f"🔒 {interaction.channel.mention} is locked.",
        ephemeral=False
    )


@bot.tree.command(
    name="unlock",
    description="I-unlock ang kasalukuyang channel (owner only)"
)
async def unlock_command(interaction: discord.Interaction):
    if not await owner_only(interaction):
        return

    overwrite = interaction.channel.overwrites_for(
        interaction.guild.default_role
    )

    overwrite.send_messages = None

    await interaction.channel.set_permissions(
        interaction.guild.default_role,
        overwrite=overwrite,
        reason="Owner requested channel unlock"
    )

    await interaction.response.send_message(
        f"🔓 {interaction.channel.mention} is unlocked.",
        ephemeral=False
    )


@bot.tree.command(
    name="create_channel",
    description="Gumawa ng text channel (owner only)"
)
async def create_channel_command(
    interaction: discord.Interaction,
    name: str,
    private: bool = False
):
    if not await owner_only(interaction):
        return

    overwrites = None

    if private:
        overwrites = {
            interaction.guild.default_role:
                discord.PermissionOverwrite(view_channel=False),

            interaction.guild.me:
                discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True
                )
        }

    channel = await interaction.guild.create_text_channel(
        name=name[:90],
        overwrites=overwrites,
        reason="Owner requested channel creation"
    )

    await interaction.response.send_message(
        f"✅ Created {channel.mention}.",
        ephemeral=False
    )


@bot.tree.command(
    name="allow_send",
    description="Payagan ang isang member na mag-send sa channel (owner only)"
)
async def allow_send_command(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await owner_only(interaction):
        return

    overwrite = interaction.channel.overwrites_for(member)
    overwrite.view_channel = True
    overwrite.send_messages = True

    await interaction.channel.set_permissions(
        member,
        overwrite=overwrite,
        reason="Owner granted channel access"
    )

    await interaction.response.send_message(
        f"✅ Allowed {member.mention} to send in "
        f"{interaction.channel.mention}.",
        ephemeral=False
    )


@bot.tree.command(
    name="deny_send",
    description="Pigilan ang member na mag-send sa channel (owner only)"
)
async def deny_send_command(
    interaction: discord.Interaction,
    member: discord.Member
):
    if not await owner_only(interaction):
        return

    overwrite = interaction.channel.overwrites_for(member)
    overwrite.send_messages = False

    await interaction.channel.set_permissions(
        member,
        overwrite=overwrite,
        reason="Owner denied channel send access"
    )

    await interaction.response.send_message(
        f"🚫 {member.mention} can no longer send in "
        f"{interaction.channel.mention}.",
        ephemeral=False
    )


@bot.tree.command(
    name="clear",
    description="Mag-delete ng recent messages (owner only)"
)
async def clear_command(
    interaction: discord.Interaction,
    amount: int
):
    if not await owner_only(interaction):
        return

    if amount < 1 or amount > 100:
        await interaction.response.send_message(
            "Choose 1 to 100 messages.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=False)

    deleted = await interaction.channel.purge(limit=amount)

    await interaction.followup.send(
        f"🧹 Deleted {len(deleted)} messages "
        f"in {interaction.channel.mention}."
    )


@bot.tree.command(
    name="website",
    description="Gumawa ng website ZIP mula sa prompt o reference image"
)
async def website_command(
    interaction: discord.Interaction,
    description: str,
    reference_image: discord.Attachment = None
):
    await interaction.response.defer(
        ephemeral=False,
        thinking=True
    )

    try:
        image_bytes = None
        content_type = "image/png"

        if reference_image is not None:
            if (
                not reference_image.content_type
                or not reference_image.content_type.startswith("image/")
            ):
                await interaction.followup.send(
                    "Image file lang ang puwedeng gawing website reference."
                )
                return

            if reference_image.size > MAX_ATTACHMENT_BYTES:
                await interaction.followup.send(
                    "Maximum image size is 8 MB."
                )
                return

            image_bytes = await reference_image.read()
            content_type = reference_image.content_type

        zip_buffer, provider, files = await make_website_zip(
            description,
            image_bytes=image_bytes,
            content_type=content_type
        )

        file = discord.File(
            zip_buffer,
            filename="sz-website-project.zip"
        )

        await interaction.followup.send(
            f"🌐 **Website project generated** using {provider.upper()}.\n"
            f"Files: {', '.join(files[:12])}\n"
            "Download the ZIP, then open `index.html` to preview. "
            "Live hosting is not automatic in this build.",
            file=file
        )

    except Exception as exc:
        await interaction.followup.send(
            f"Website generation failed: {str(exc)[:700]}"
        )


@bot.event
async def on_command_error(ctx, error):
    log.error("Command error: %s", error)

    try:
        await ctx.reply(
            "May command error. Tingnan ang Railway logs.",
            mention_author=False
        )

    except discord.HTTPException:
        pass


if not DISCORD_TOKEN:
    raise RuntimeError(
        "Missing DISCORD_TOKEN in Railway Variables"
    )

if OWNER_USER_ID == 0:
    log.warning(
        "OWNER_USER_ID is not configured; owner-only commands are disabled."
    )

if not any((openai_client, claude_client, gemini_client)):
    log.warning("No AI provider API keys configured.")

bot.run(DISCORD_TOKEN)
