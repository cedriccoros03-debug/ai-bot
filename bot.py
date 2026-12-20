
import os
import discord
from discord.ext import commands
from discord import app_commands
from openai import OpenAI

TOKEN = os.getenv("DISCORD_TOKEN")
AI_KEY = os.getenv("OPENAI_API_KEY")

if not TOKEN or not AI_KEY:
    raise RuntimeError("Missing DISCORD_TOKEN or OPENAI_API_KEY")

ai = OpenAI(api_key=AI_KEY)

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    synced = await bot.tree.sync()
    print(f"SZ AGENT ONLINE: {bot.user}")
    print(f"Registered {len(synced)} slash commands")


@bot.tree.command(name="ping", description="Check bot status")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("💜 SZ AGENT is online!")


@bot.tree.command(name="ai", description="Chat with SZ Agent AI")
@app_commands.describe(message="Your message to the AI")
async def ai_chat(interaction: discord.Interaction, message: str):
    await interaction.response.defer(thinking=True)

    try:
        response = ai.responses.create(
            model="gpt-4.1-mini",
            instructions="You are SZ AGENT, a helpful Discord AI assistant. Reply clearly and concisely.",
            input=message
        )

        answer = response.output_text or "No response received."
        await interaction.followup.send(answer[:1900])

    except Exception as error:
        print("AI error:", error)
        await interaction.followup.send(
            "AI service is temporarily unavailable."
        )


@bot.tree.command(name="emoji", description="Get emoji suggestions")
@app_commands.describe(topic="What emoji do you need?")
async def emoji(interaction: discord.Interaction, topic: str):
    await interaction.response.defer(thinking=True)

    try:
        response = ai.responses.create(
            model="gpt-4.1-mini",
            instructions="Suggest 8 relevant emojis for the user's topic. Return emojis with short labels.",
            input=topic
        )

        await interaction.followup.send(response.output_text[:1900])

    except Exception as error:
        print("Emoji error:", error)
        await interaction.followup.send("Emoji assistant unavailable.")


@bot.tree.command(name="clear", description="Delete messages")
@app_commands.describe(amount="Number of messages to delete")
@app_commands.checks.has_permissions(manage_messages=True)
async def clear(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, 1, 100]
):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await interaction.followup.send(
        f"🧹 Deleted {len(deleted)} messages."
    )


@bot.tree.command(name="help", description="Show SZ Agent commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="💜 SZ AGENT COMMANDS",
        description=(
            "`/ai` — AI Chat\n"
            "`/emoji` — AI Emoji Assistant\n"
            "`/help` — List commands\n"
            "`/clear` — Message cleanup\n"
            "`/ping` — Check bot status"
        ),
        color=discord.Color.purple()
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):
    if isinstance(error, app_commands.MissingPermissions):
        message = "You don't have permission to use this command."
    else:
        print("Command error:", error)
        message = "Something went wrong while executing the command."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


bot.run(TOKEN)
