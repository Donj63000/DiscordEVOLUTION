from __future__ import annotations

import discord


class ImageEditModal(discord.ui.Modal, title="Modifier cette image"):
    instruction = discord.ui.TextInput(
        label="Que souhaites-tu changer ?",
        placeholder="Ajoute le nom de notre guilde et conserve les personnages.",
        style=discord.TextStyle.paragraph, min_length=1, max_length=4000,
    )

    def __init__(self, cog, key, token):
        super().__init__(timeout=180)
        self.cog, self.key, self.token = cog, key, token

    async def on_submit(self, interaction):
        await self.cog.image_followup(interaction, self.key, self.token, self.instruction.value)


class ImageActions(discord.ui.View):
    def __init__(self, cog, entry, *, timeout=900):
        super().__init__(timeout=timeout)
        self.cog, self.key, self.token = cog, entry.key, entry.token

    async def interaction_check(self, interaction):
        entry = self.cog._image_sessions.get(self.key)
        if interaction.user.id != self.key[2]:
            await interaction.response.send_message(
                "Ces boutons appartiennent à l'auteur de la demande. Pour ton propre montage, "
                "réponds à l'image dans ce salon en mentionnant Evo.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
        if entry is None or entry.token != self.token:
            await interaction.response.send_message(
                "Cet échange a expiré ou une nouvelle image a été créée. "
                "Réponds à la dernière image ou joins-la de nouveau.",
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
        return True

    @discord.ui.button(label="Modifier", style=discord.ButtonStyle.primary)
    async def edit(self, interaction, button):
        await interaction.response.send_modal(ImageEditModal(self.cog, self.key, self.token))

    @discord.ui.button(label="Nouvelle variante", style=discord.ButtonStyle.secondary)
    async def variation(self, interaction, button):
        await self.cog.image_followup(
            interaction, self.key, self.token,
            "Crée une nouvelle variante de cette image, en conservant son sujet et ses éléments importants.",
        )
