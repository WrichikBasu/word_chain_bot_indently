"""Cog that contains common logic and infrastructure."""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
from collections import defaultdict, deque
from enum import Enum
from logging.config import fileConfig
from typing import TYPE_CHECKING, List, Optional

import aiohttp
import discord
from aiohttp import ClientConnectionError, ClientSession, ClientTimeout
from bs4 import BeautifulSoup
from discord import Guild, Member, Permissions
from discord.ext import commands
from discord.ext.commands import Cog
from pydantic import BaseModel, ConfigDict, RootModel, field_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import CursorResult, and_, exists, insert, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from consts import (COG_NAME_COMMON, DISCORD_UNKNOWN_MEMBER, DISCORD_UNKNOWN_ROLE, DISCORD_UNKNOWN_USER,
                    GLOBAL_BLACKLIST_2_LETTER_WORDS_EN, GLOBAL_BLACKLIST_N_LETTER_WORDS_EN, HISTORY_LENGTH,
                    LOGGER_NAME_COMMON_COG, RELIABLE_ROLE_ACCURACY_THRESHOLD, RELIABLE_ROLE_KARMA_THRESHOLD, SETTINGS,
                    USER_AGENT, GameMode)
from language import Language, LanguageInfo
from model import BlacklistModel, MemberModel, ServerConfig, ServerConfigModel, WhitelistModel, WordCacheModel

if TYPE_CHECKING:
    from main import WordChainBot

fileConfig(fname='config.ini')
logger = logging.getLogger(LOGGER_NAME_COMMON_COG)


class CommonCog(Cog, name=COG_NAME_COMMON):


    def __init__(self, bot: WordChainBot):
        self.bot: WordChainBot = bot

        self.server_configs: dict[int, ServerConfig] = dict()
        self.server_failed_roles: dict[int, Optional[discord.Role]] = defaultdict(lambda: None)
        self.server_reliable_roles: dict[int, Optional[discord.Role]] = defaultdict(lambda: None)

        # maps from server_id -> member_id -> game_mode -> deque
        self.server_histories: dict[int, dict[int, dict[GameMode, deque[str]]]] = defaultdict(
            lambda: defaultdict(lambda: defaultdict(lambda: deque(maxlen=HISTORY_LENGTH))))

        # (server_id, game_mode) with completed rejoin: no messages were missed, or the online/warning message was sent, plus new servers
        self.games_ready: set[tuple[int, GameMode]] = set()
        # ensures that only one rejoin per guild runs at once (restart rejoin, on-demand rejoin, guild join)
        self.rejoin_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        # maps from channel_id -> id of the online message sent on rejoin, older messages must not be processed
        self.rejoin_cutoffs: dict[int, int] = dict()

        super().__init__()

    # ----------------------------------------------------------------------------------------------------------------

    async def cog_load(self) -> None:
        logger.info(f'Cog {self.qualified_name} loaded.')
        if self.bot.is_ready():
            logger.info('Bot is ready, proceeding with preparation of configs.')
            await self.prepare_configs(perform_rejoin=False)
        else:
            logger.info('Bot is not ready yet, delaying preparation of configs.')

    # ----------------------------------------------------------------------------------------------------------------

    async def cog_unload(self) -> None:
        logger.info('Removing commands...')

        for command in self.bot.tree.get_commands():  # Loop through all commands in the bot
            if command in self.__cog_commands__:  # And remove the ones that are in the specified cog
                self.bot.tree.remove_command(command.name)

        logger.info(f'Cog {self.qualified_name} unloaded.')

    # ---------------------------------------------------------------------------------------------------------------

    async def ensure_ready(self, guild: discord.Guild, game_modes: list[GameMode],
                           trigger_message: discord.Message | None = None) -> None:
        """
        Ensures that given game modes of given guild are ready, performs the rejoin for those that are not.

        If `trigger_message` is given, it is the message that caused this call, and `game_modes` must only contain the
        game mode of its channel. If it continues the chain, a rejoin message is skipped, and the game continues as
        usual. If it does not, a warning message is sent.

        Callers must not hold a DB connection, because the rejoin may take a while due to API calls.
        """
        if all((guild.id, game_mode) in self.games_ready for game_mode in game_modes):
            return

        async with self.rejoin_locks[guild.id]:
            # another message or the restart rejoin may have completed the rejoin while waiting for the lock
            pending_game_modes = [game_mode for game_mode in game_modes if (guild.id, game_mode) not in self.games_ready]
            if not pending_game_modes:
                return

            await self.ensure_config(guild)
            await self._rejoin(self.server_configs[guild.id], guild, '**I\'m now online!**', pending_game_modes,
                               trigger_message)

    # ---------------------------------------------------------------------------------------------------------------

    def is_ready(self, guild_id: int, game_mode: GameMode) -> bool:
        """
        Checks if the rejoin for given game mode of given guild has been completed.
        """
        return (guild_id, game_mode) in self.games_ready

    # ---------------------------------------------------------------------------------------------------------------

    def is_before_rejoin_cutoff(self, message: discord.Message) -> bool:
        """
        Checks if the message was sent before the online message or the warning of a rejoin in its channel. Those
        messages are based on an outdated chain and must not be processed.
        """
        return message.id < self.rejoin_cutoffs.get(message.channel.id, 0)

    # ---------------------------------------------------------------------------------------------------------------

    async def _rejoin(self, config: ServerConfig, guild: discord.Guild, main_description: str,
                      game_modes: list[GameMode], trigger_message: discord.Message | None = None) -> None:
        """
        Handles the complete workflow of making given game modes of a guild ready.
        This includes:
        - loading discord roles
        - sending a message with the last word
          - if there were messages sent after the last word that were potentially not registered
          - or if the last message is unavailable
          - but not if the trigger message continues the known chain, it is processed against it instead
            - if it does not continue the known chain, a warning message is sent instead
        - setting the rejoin cutoff to the sent message, so older messages are not processed anymore
        - marking the game modes as ready which is a precondition for further messages being processed

        Must be called with the rejoin lock of the guild being held.
        """
        self.load_discord_roles(guild)

        for game_mode in game_modes:
            try:
                channel = self.bot.get_channel(config.game_state[game_mode].channel_id)
                # make sure we have a TextChannel that is not None and that has a last message id
                if not isinstance(channel, discord.TextChannel) or channel.last_message_id is None:
                    continue
            except discord.errors.HTTPException:
                continue

            state = config.game_state[game_mode]

            # a trigger message that continues the known chain is processed against it, even if messages were missed
            if (trigger_message is not None and trigger_message.channel.id == channel.id and
                    (not state.current_word or
                     trigger_message.content.lower()[:game_mode.value] == state.current_word[-game_mode.value:]) and
                    (SETTINGS.single_player or trigger_message.author.id != state.last_member_id)):
                logger.debug(f'Skipped rejoin message for {guild.name} ({guild.id}) in game mode {game_mode}, '
                             f'trigger message continues the chain')
                continue

            try:
                if trigger_message is not None and trigger_message.channel.id == channel.id:
                    # the trigger message is the latest message itself, so the one before it has to match the state
                    previous_messages = [m async for m in channel.history(limit=1, before=trigger_message)]
                    reference_message = previous_messages[0] if previous_messages else None
                else:
                    reference_message = await channel.fetch_message(channel.last_message_id)
                if (reference_message and
                        reference_message.author.id == state.last_member_id and
                        reference_message.content.lower() == state.current_word):
                    logger.debug(f'Skipped rejoin message for {guild.name} ({guild.id}) in game mode {game_mode}')
                    continue
            except discord.errors.HTTPException:
                pass

            if trigger_message is not None and trigger_message.channel.id == channel.id:
                # a play attempt gets a warning like other inputs that are not taken into account, not an online message
                if state.current_word:
                    # the mention shows the name without a member lookup, it does not ping due to the allowed mentions
                    last_member = f' by <@{state.last_member_id}>' if state.last_member_id else ''
                    continuation = (f'Please continue with a word starting with '
                                    f'**{state.current_word[-game_mode.value:]}** '
                                    f'(last valid word: *{state.current_word}*{last_member}).')
                else:
                    continuation = 'Please enter another word.'
                await self.add_reaction(trigger_message, '⚠️')
                warning_message = await self.send_message_to_channel(channel, f'''I have just restarted and may have missed \
some messages, so your word has **not** been taken into account.
The chain has **not** been broken. {continuation}''', discord.AllowedMentions.none())
                # the trigger message must be dropped anyway, even if the warning could not be sent
                self.rejoin_cutoffs[channel.id] = warning_message.id if warning_message else trigger_message.id + 1
                continue

            emb: discord.Embed = discord.Embed(description=main_description,
                                               colour=discord.Color.brand_green())

            if state.high_score > 0:
                emb.description += f'\n\n:fire: Let\'s beat the high score of {state.high_score}! :fire:\n'

            if state.current_word:
                emb.add_field(name='Last valid word', value=f'{state.current_word}', inline=True)
                token = state.current_word[-game_mode.value:]
                emb.description += f'Continue with a word starting with `{token}`\n'

                if state.last_member_id:
                    emb.add_field(name='Last input by', value=f'<@{state.last_member_id}>', inline=True)

            emb.add_field(name='Game mode', value=f'{game_mode.display_name} Mode', inline=True)

            try:
                online_message = await channel.send(embed=emb)
                self.rejoin_cutoffs[channel.id] = online_message.id
            except discord.errors.HTTPException:
                logger.info(f'Could not send ready message to {guild.name} ({guild.id}) due to missing permissions.')

        self.games_ready.update((guild.id, game_mode) for game_mode in game_modes)

    # ---------------------------------------------------------------------------------------------------------------

    async def ensure_config(self, guild: discord.Guild, connection: AsyncConnection | None = None) -> None:
        """
        Ensures that a config is present for given guild.
        """
        caller_frame = inspect.currentframe().f_back
        caller_function_name = caller_frame.f_code.co_name
        caller_filename = caller_frame.f_code.co_filename.removeprefix(os.getcwd() + os.sep)
        caller_lineno = caller_frame.f_lineno

        logger.debug(f'{caller_function_name} at {caller_filename}:{caller_lineno} requests ensure_config for {guild.id} (shard {guild.shard_id})')

        if guild.id in self.server_configs:
            logger.debug(f'ensure_config for guild {guild.id} (shard {guild.shard_id}): config already in cache')
            return

        async def _ensure_config(_guild_id: int, _connection: AsyncConnection):
            try:
                new_config = ServerConfig(server_id=_guild_id)
                stmt = insert(ServerConfigModel).values(**new_config.to_sqlalchemy_dict())
                await _connection.execute(stmt)
                self.server_configs[new_config.server_id] = new_config
                self.games_ready.update((new_config.server_id, game_mode) for game_mode in GameMode)
                logger.warning(f'ensure_config for guild {_guild_id}: new config created')
                logger.warning(f'trace: {caller_function_name} at {caller_filename}:{caller_lineno} for {guild.id} (shard {guild.shard_id})')
            except SQLAlchemyError as e:
                if "UNIQUE constraint failed" in str(e):
                    stmt = select(ServerConfigModel).where(ServerConfigModel.server_id == _guild_id)
                    result: CursorResult = await _connection.execute(stmt)
                    configs = [ServerConfig.from_sqlalchemy_row(row) for row in result]
                    if len(configs) == 1:
                        config = configs[0]
                        self.server_configs[config.server_id] = config
                        logger.warning(f'ensure_config for guild {_guild_id} (shard {guild.shard_id}): config loaded from db')
                        logger.warning(f'trace: {caller_function_name} at {caller_filename}:{caller_lineno} for {guild.id} (shard {guild.shard_id})')
                    else:
                        logger.critical(f'ensure_config for guild {_guild_id} (shard {guild.shard_id}): received {len(configs)} configs from DB')
                else:
                    logger.exception(f'ensure_config for guild {_guild_id} (shard {guild.shard_id}): unexpected DB error')

        if connection is None:
            async with self.bot.db_connection() as managed_connection:
                await _ensure_config(guild.id, managed_connection)
                await managed_connection.commit()
        else:
            await _ensure_config(guild.id, connection)

    # ---------------------------------------------------------------------------------------------------------------

    async def prepare_configs(self, /, *, perform_rejoin: bool):
        logger.info('Preparing configs...')

        await self.bot.change_presence(status=discord.Status.idle)
        # load all configs and make sure each guild has one entry
        async with self.bot.db_connection() as connection:
            stmt = select(ServerConfigModel)
            result: CursorResult = await connection.execute(stmt)
            configs = [ServerConfig.from_sqlalchemy_row(row) for row in result]
            self.server_configs = {config.server_id: config for config in configs}

            db_servers = {config.server_id for config in configs}
            current_servers = {guild.id for guild in self.bot.guilds}

            servers_without_config = current_servers - db_servers  # those that do not have a config in the db

            for server_id in servers_without_config:
                new_config = ServerConfig(server_id=server_id)
                stmt = insert(ServerConfigModel).values(**new_config.to_sqlalchemy_dict())
                await connection.execute(stmt)
                logger.debug(f'created config for {server_id} in db')
                self.server_configs[server_id] = new_config

            await connection.commit()

        if perform_rejoin:
            for (index, guild) in enumerate(self.bot.guilds, start=1):
                try:
                    await self.ensure_ready(guild, list(GameMode))
                except Exception:  # noqa: catch all exceptions here to allow to continue with other guilds
                    logger.exception(f'Rejoin failed for {guild.name} ({guild.id})')
                if index % 100 == 0 or index == len(self.bot.guilds):
                    logger.info(f'{index}/{len(self.bot.guilds)} guilds ready')
        else:
            self.games_ready = {(g.id, game_mode) for g in self.bot.guilds for game_mode in GameMode}

        await self.bot.change_presence(status=discord.Status.online)
        logger.info(f'Loaded {len(self.server_configs)} server configs, running on {len(self.bot.guilds)} servers')

    # ---------------------------------------------------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_ready(self):
        logger.info('Bot is ready now, proceeding with preparation of configs.')
        await self.prepare_configs(perform_rejoin=True)

    # ---------------------------------------------------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        logger.info(f'Joined guild {guild.name} ({guild.id})')

        if guild.id in self.server_configs:
            async with self.rejoin_locks[guild.id]:
                await self._rejoin(self.server_configs[guild.id], guild, '**Welcome back!**', list(GameMode))
            logger.info(f'Config already present for {guild.name} ({guild.id})')
            return

        # rejoin happens outside the database connection lock, because the rejoin can take some time
        rejoin_config: ServerConfig | None = None
        async with self.bot.db_connection() as connection:
            try:
                new_config = ServerConfig(server_id=guild.id)
                stmt = insert(ServerConfigModel).values(**new_config.to_sqlalchemy_dict())
                await connection.execute(stmt)
                await connection.commit()
                self.server_configs[new_config.server_id] = new_config
                self.games_ready.update((guild.id, game_mode) for game_mode in GameMode)
                logger.info(f'Config created for guild {guild.name} ({guild.id})')
            except SQLAlchemyError as e:
                if 'UNIQUE constraint failed' in str(e):
                    stmt = select(ServerConfigModel).where(ServerConfigModel.server_id == guild.id)
                    result: CursorResult = await connection.execute(stmt)
                    configs = [ServerConfig.from_sqlalchemy_row(row) for row in result]
                    if len(configs) == 1:
                        config = configs[0]
                        self.server_configs[config.server_id] = config
                        rejoin_config = config
                        logger.info(f'Config loaded from DB for guild {guild.name} ({guild.id})')
                    else:
                        # this should actually never happen
                        logger.critical(f'unable to insert new config, but DB returned {len(configs)} configs, expected exactly 1 config')
                else:
                    logger.exception('unexpected DB error')

        if rejoin_config is not None:
            async with self.rejoin_locks[guild.id]:
                await self._rejoin(rejoin_config, guild, '**Welcome back!**', list(GameMode))

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    async def add_reaction(message: discord.Message, emoji: str | discord.Emoji | discord.PartialEmoji) -> None:
        """
        Adds the reaction to the given message, with error handling for missing permissions.

        Parameters
        ----------
        message : discord.Message
            The message to add the reaction to.
        emoji : str | discord.Emoji | discord.PartialEmoji
            The emoji to add.
        """
        try:
            await message.add_reaction(emoji)
        except discord.errors.Forbidden:
            pass
        except discord.errors.NotFound:
            logger.warning("Failed to add reaction as message was not found.")

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    async def send_message_to_channel(channel: discord.abc.Messageable, content: str,
                                      allowed_mentions: discord.AllowedMentions | None = None) -> discord.Message | None:
        """
        Sends a message to the given channel, with error handling for missing permissions.

        Parameters
        ----------
        channel : discord.TextChannel
            The channel to send the message to.
        content : str
            The content of the message.
        allowed_mentions : discord.AllowedMentions | None
            The mentions that are allowed to ping, or None to use the default of the bot.

        Returns
        -------
        discord.Message | None
            The sent message, or None if it could not be sent.
        """
        try:
            return await channel.send(content, allowed_mentions=allowed_mentions)
        except discord.errors.Forbidden:
            return None

    # ---------------------------------------------------------------------------------------------------------------

    def load_discord_roles(self, guild: discord.Guild):
        """
        Sets the `self.server_failed_roles` and `self.server_reliable_roles` variables.
        """
        # no ensure_config needed here, this is already done in the upper call frame
        config = self.server_configs[guild.id]
        if config.failed_role_id is not None:
            self.server_failed_roles[guild.id] = discord.utils.get(guild.roles, id=config.failed_role_id)
        else:
            self.server_failed_roles[guild.id] = None

        if config.reliable_role_id is not None:
            self.server_reliable_roles[guild.id] = discord.utils.get(guild.roles, id=config.reliable_role_id)
        else:
            self.server_reliable_roles[guild.id] = None

    # ---------------------------------------------------------------------------------------------------------------

    async def add_remove_reliable_role(self, guild: discord.Guild, connection: AsyncConnection):
        """
        Adds/removes the reliable role if present to make sure it matches the rules.

        Criteria for getting the reliable role:
        1. Accuracy must be >= `RELIABLE_ROLE_ACCURACY_THRESHOLD`. (Accuracy = correct / (correct + wrong))
        2. Karma must be >= `RELIABLE_ROLE_KARMA_THRESHOLD`
        """
        role = self.server_reliable_roles[guild.id]
        if role:
            try:
                stmt = select(MemberModel.member_id).where(
                    MemberModel.server_id == guild.id,
                    MemberModel.karma > RELIABLE_ROLE_KARMA_THRESHOLD,
                    (MemberModel.correct / (MemberModel.correct + MemberModel.wrong)) > RELIABLE_ROLE_ACCURACY_THRESHOLD
                )
                result: CursorResult = await connection.execute(stmt)
                db_members: set[int] = {row[0] for row in result}
                role_members: set[int] = {member.id for member in role.members}

                only_db_members = db_members - role_members  # those that should have the role but do not
                only_role_members = role_members - db_members  # those that have the role but should not

                for member_id in only_db_members:
                    member: Optional[discord.Member] = guild.get_member(member_id)
                    if member:
                        try:
                            await member.add_roles(role)
                        except discord.NotFound as e:
                            if e.code in [DISCORD_UNKNOWN_MEMBER, DISCORD_UNKNOWN_USER]:
                                # member unavailable, continue
                                continue
                            else:
                                raise

                for member_id in only_role_members:
                    member: Optional[discord.Member] = guild.get_member(member_id)
                    if member:
                        try:
                            await member.remove_roles(role)
                        except discord.NotFound as e:
                            if e.code in [DISCORD_UNKNOWN_MEMBER, DISCORD_UNKNOWN_USER]:
                                # member unavailable, continue
                                continue
                            else:
                                raise

            except discord.Forbidden:
                # no permission to assign roles, nothing we can do here, suppress error
                pass
            except discord.NotFound as e:
                if e.code == DISCORD_UNKNOWN_ROLE:
                    # role not found, presumably deleted, drop role from cache, suppress error
                    logger.warning(f'Reliable role {role.id} not found, removing role from cache')
                    self.server_reliable_roles[guild.id] = None
                else:
                    raise

    # ---------------------------------------------------------------------------------------------------------------

    async def add_remove_failed_role(self, guild: discord.Guild, connection: AsyncConnection):
        """
        Adds the `failed_role` to the user whose id is stored in `failed_member_id`.
        Removes the failed role from all other users.
        Does not proceed if failed role has not been set.
        If `failed_role` is not `None` but `failed_member_id` is `None`, then simply removes
        the failed role from all members who have it currently.
        """
        role = self.server_failed_roles[guild.id]
        if role:
            try:
                handled_member = False
                await self.ensure_config(guild, connection)
                config = self.server_configs[guild.id]
                for member in role.members:
                    if config.failed_member_id == member.id:
                        # Current failed member already has the failed role, so just continue
                        handled_member = True
                        continue
                    else:
                        # Either failed_member_id is None, or this member is not the current failed member.
                        # In either case, we have to remove the role.
                        try:
                            await member.remove_roles(role)
                        except discord.NotFound as e:
                            if e.code in [DISCORD_UNKNOWN_MEMBER, DISCORD_UNKNOWN_USER]:
                                continue
                            else:
                                raise

                if not handled_member and config.failed_member_id is not None:
                    # Current failed member does not yet have the failed role
                    try:
                        failed_member = await guild.fetch_member(config.failed_member_id)
                        await failed_member.add_roles(role)
                    except discord.NotFound as e:
                        if e.code in [DISCORD_UNKNOWN_MEMBER, DISCORD_UNKNOWN_USER]:
                            # Member is no longer in the server
                            config.failed_member_id = None
                            config.correct_inputs_by_failed_member = 0
                            await config.sync_to_db_with_connection(connection)
                        else:
                            raise

            except discord.Forbidden:
                # no permission to assign roles, nothing we can do here, suppress error
                pass
            except discord.NotFound as e:
                if e.code == DISCORD_UNKNOWN_ROLE:
                    # role not found, presumably deleted, drop role from cache, suppress error
                    logger.warning(f'Failed role {role.id} not found, removing role from cache')
                    self.server_failed_roles[guild.id] = None
                else:
                    raise

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    def word_matches_pattern(word: str, language_info: LanguageInfo) -> bool:
        """
        Check if the given word matches the pattern for allowed words.

        Parameters
        ----------
        word : str
            The word to check.
        language_info : LanguageInfo
            Language info to check validity

        Returns
        -------
        bool
            `True` if the word matches the pattern, otherwise `False`.
        """
        return True if re.search(language_info.allowed_word_regex, word.lower()) else False

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    async def query_wiktionary_titles(session: ClientSession, word: str, language_code: str,
                                      restrict_to_language: Language | None = None) -> list[str] | None:
        """
        Queries the Wiktionary API of the given language for the titles of all pages matching the given word,
        regardless of capitalization.

        Wiktionary page titles are case-sensitive, so the common capitalizations are looked up as exact titles.
        Other capitalizations (e.g. with capitals inside the word) are covered by the prefix search, which is
        case-insensitive, but only returns a limited number of results in an order we cannot influence.
        When restricted to a language, prefix search is not used, because it does not return category information.

        Parameters
        ----------
        session : ClientSession
            The session to send the request with.
        word : str
            The word to be searched for.
        language_code : str
            The code of the Wiktionary to search in.
        restrict_to_language : Language | None
            Restrict results to be of this language

        Returns
        -------
        list[str] | None
            The titles of the existing pages matching the word, or None if the query failed.
        """
        variants: list[str] = list(dict.fromkeys([word, word.lower(), word.capitalize(), word.upper()]))

        extra_search_params: dict[str, str] = {} if not restrict_to_language else {
            'prop': 'categories',
            'clcategories': '|'.join(
                [
                    f'Category:{restrict_to_language.display_name} lemmas',
                    f'Category:{restrict_to_language.display_name} non-lemma forms'
                ]
            ),
            'cllimit': 'max'
        }

        url: str = f"https://{language_code}.wiktionary.org/w/api.php"
        params: dict = {
            "action": "query",
            "format": "json",
            "formatversion": "2",
            "titles": '|'.join(variants),
            "list": "prefixsearch",
            "pssearch": word,
            "psnamespace": "0",
            "pslimit": "7",
            "psprofile": "strict",
            **extra_search_params
        }

        try:
            async with session.get(url=url, params=params) as response:
                if response.status >= 400:
                    logger.error(f'Received status code {response.status} from {language_code} Wiktionary API query.')
                    return None

                data = await response.json()
                if 'error' in data:
                    logger.error(f'Received error from {language_code} Wiktionary API query: {data["error"]}')
                    return None

                titles: list[str] = [page['title'] for page in data['query']['pages']
                                     if not page.get('missing', False) and (not restrict_to_language or page.get('categories'))]
                if not restrict_to_language:
                    # prefix search results carry no categories, so they can only be used for unrestricted lookups
                    titles += [match['title'] for match in data['query']['prefixsearch']
                               if match['title'].lower() == word.lower()]

                return list(dict.fromkeys(titles))

        except TimeoutError:
            logger.error(f'Timeout error raised when trying to get the {language_code} query result.')
        except ClientConnectionError:
            logger.error(f'Connection failed when trying to get the {language_code} query result.')
        except Exception as ex:
            logger.error(f'An exception was raised while getting the {language_code} query result:\n{ex}')
        return None

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    async def query_wiktionary_existence(word: str, languages: list[Language]) -> dict[Language, ApiResponse]:
        """
        Queries the Wiktionary API of each given language in parallel to find the given word.

        Languages with alternative lookup languages are additionally looked up in the Wiktionaries of those, restricted
        to entries of the original language.

        Parameters
        ----------
        word : str
             The word to be searched for.
        languages : list[Language]
             A list of languages to search in.

        Returns
        -------
        dict[Language, ApiResponse]
            For each language the combined result of its queries.
        """
        headers: dict = {
            "User-Agent": USER_AGENT
        }

        # (original language, code of the Wiktionary to query, language to restrict the results to)
        lookups: list[tuple[Language, str, Language | None]] = [
            lookup
            for language in languages
            for lookup in [
                (language, language.value.code, None),
                *((language, alternative.value.code, language) for alternative in language.alternative_lookup_languages)
            ]
        ]

        async def fetch(s: ClientSession, wiki_code: str, restrict_to_language: Language | None) -> ApiResponse:
            titles: list[str] | None = await CommonCog.query_wiktionary_titles(s, word, wiki_code, restrict_to_language)
            if titles is None:
                return ApiResponse.ERROR
            return ApiResponse.WORD_EXISTS if titles else ApiResponse.WORD_DOESNT_EXIST

        async with aiohttp.ClientSession(headers=headers, timeout=ClientTimeout(total=5)) as session:
            responses = await asyncio.gather(
                *(fetch(session, wiki_code, restrict_to_language) for _, wiki_code, restrict_to_language in lookups)
            )

        # existing in any lookup of a language wins, otherwise an error makes the result of that language unreliable
        priority: list[ApiResponse] = [ApiResponse.WORD_EXISTS, ApiResponse.ERROR, ApiResponse.WORD_DOESNT_EXIST]
        result: dict[Language, ApiResponse] = {}
        for (language, _, _), response in zip(lookups, responses):
            result[language] = min(result.get(language, response), response, key=priority.index)
        return result

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    async def query_wiktionary_definitions(word: str, languages: List[Language]) -> dict[Language, list[Definition]] | None:
        """
        Queries the Wiktionary API to find the definition of a given word for given languages.

        First, the titles of all pages matching the word are looked up, then the definitions are fetched for those
        pages only.

        Parameters
        ----------
        word : str
             The word to be searched for.
        languages : list[Language]
             A list of languages to search in.

        Returns
        -------
        dict[Language, list[Definition]] | None
              The definitions found per language, or None if the queries failed.
        """
        result: dict[Language, list[Definition]] = {}

        headers: dict = {
            "User-Agent": USER_AGENT
        }

        async def fetch(s: ClientSession, title: str) -> DefinitionResult | None:
            url: str = f"https://en.wiktionary.org/api/rest_v1/page/definition/{title}?redirect=true"

            try:
                async with s.get(url=url) as response:
                    if response.status == 200:
                        data = await response.json()
                        return DefinitionResult.model_validate(data)
                    if response.status == 404:
                        # page exists, but no definitions could be extracted from it
                        return DefinitionResult.model_validate({})
                    logger.error(f'Received status code {response.status} from definition query for "{title}".')
                    return None

            except TimeoutError:
                logger.error('Timeout error raised when trying to get the definition query result.')
            except ClientConnectionError:
                logger.error('Connection failed when trying to get the definition query result.')
            except Exception as ex:
                logger.error(f'An exception was raised while getting the definition query result:\n{ex}')
            return None

        async with aiohttp.ClientSession(headers=headers, timeout=ClientTimeout(total=5)) as session:
            # the definitions endpoint is only available in the English Wiktionary, which covers all languages
            titles: list[str] | None = await CommonCog.query_wiktionary_titles(session, word, 'en')
            if titles is None:
                return None

            responses = await asyncio.gather(*(fetch(session, title) for title in titles))

        if titles and all(converted is None for converted in responses):
            # if all failed, there must be an issue, thus we return None here
            return None

        for converted in responses:
            converted: DefinitionResult | None
            if converted is None:
                continue
            for language in languages:
                if language.value.code in converted.root:
                    if language in result:
                        result[language].extend(converted.root[language.value.code])
                    else:
                        result[language] = converted.root[language.value.code]

        return result

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    async def add_existing_words_to_cache(word: str, responses: dict[Language, ApiResponse],
                                          connection: AsyncConnection) -> None:
        """
        Adds the given word to the cache for every language it was found in.

        Parameters
        ----------
        word : str
            The word that was queried.
        responses : dict[Language, ApiResponse]
            The query results per language, as returned by `query_word_existence`.
        connection : AsyncConnection
            The AsyncConnection object to access the db.
        """
        for language, response in responses.items():
            if response == ApiResponse.WORD_EXISTS:
                await CommonCog.add_word_to_cache(word, language, connection)

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    async def is_word_in_cache(word: str, connection: AsyncConnection, languages: List[Language]) -> Language | None:
        """
        Check if a word is in the correct word cache schema.

        Note that if this returns `True`, then the word is definitely correct. But, if this returns `False`, it
        only means that the word does not yet exist in the schema. It does NOT mean that the word is wrong.

        Parameters
        ----------
        word : str
            The word to be searched for in the schema.
        connection : AsyncConnection
            The Cursor object to access the schema.
        languages : list[Language]
            A list of languages to search in.

        Returns
        -------
        Language | None
            Language of the word if the word exists in the cache, otherwise `None`.
        """
        stmt = select(WordCacheModel.language).where(
            and_(WordCacheModel.word == word, WordCacheModel.language.in_([language.value.code for language in languages]))
        )
        result: CursorResult = await connection.execute(stmt)
        code: str | None = result.scalar()
        return Language.from_language_code(code) if code else None

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    async def add_word_to_cache(word: str, language: Language, connection: AsyncConnection) -> None:
        """
        Adds a word to the word cache schema.

        Parameters
        ----------
        word : str
            The word to be added.
        language : Language
            The language the word belongs to.
        connection : AsyncConnection
            The connection to access the schema.
        """
        if not await CommonCog.is_word_blacklisted(word):  # Do NOT insert globally blacklisted words into the cache
            if not re.search(language.value.allowed_word_regex, word):
                logger.warning(f'The word "{word}" is not a legal word in {language.display_name}, but was tried '
                               f'to be added to the cache for words in that language.')
                return

            stmt = insert(WordCacheModel) \
                .values(word=word, language=language.value.code) \
                .prefix_with('OR IGNORE')
            await connection.execute(stmt)

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    async def is_word_blacklisted(word: str, server_id: Optional[int] = None,
                                  connection: Optional[AsyncConnection] = None) -> bool:
        """
        Checks if a word is blacklisted for all languages enabled in the guild.

        Checking hierarchy:
            Is the word an English word?
                ├── Yes
                │   ├── Check global blacklists/whitelists.
                │   └── Check server blacklist.
                └── No
                    └── Check server blacklist.

        Do not pass the `server_id` or `connection` instance if you want to query the global blacklists only.

        Parameters
        ----------
        word : str
            The word that is to be checked.
        server_id : Optional[int] = None
            The guild which is calling this function. Default: `None`.
        connection : Optional[AsyncConnection] = None
            An instance of AsyncConnection through which the DB will be accessed. Default: `None`.

        Returns
        -------
        bool
            `True` if the word is blacklisted, otherwise `False`.
        """

        # +++++++++++++++++++++++++++++++++++++++++++++++++++++++++++
        # GLOBAL BLACKLISTS & WHITELISTS (English)
        # -----------------------------------------
        # Check these if and only if all letters in
        # the word belong to the English alphabet.
        # +++++++++++++++++++++++++++++++++++++++++++++++++++++++++++

        if re.search(Language.ENGLISH.value.allowed_word_regex, word):

            if word in GLOBAL_BLACKLIST_2_LETTER_WORDS_EN or word in GLOBAL_BLACKLIST_N_LETTER_WORDS_EN:
                return True

        # +++++++++++++ Global Blacklist and whitelist checking complete ++++++++++++++++++++

        # If the control is here, it means that the word has neither been globally
        # blacklisted nor whitelisted, or is not an English word.

        # Now, if `server` and `connection` are both not `None`, we proceed to check the server
        # blacklist and whitelist. Otherwise, we return `False`.

        if server_id is None or connection is None:
            return False

        # Check server blacklist
        stmt = select(exists(BlacklistModel).where(
            BlacklistModel.server_id == server_id,
            BlacklistModel.word == word
        ))
        result: CursorResult = await connection.execute(stmt)
        return bool(result.scalar())

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    async def is_word_whitelisted(word: str, server_id: int, connection: AsyncConnection) -> bool:
        """
        Checks if a word is whitelisted.

        Note that whitelist has higher priority than blacklist.

        Parameters
        ----------
        word : str
            The word that is to be checked.
        server_id : int
            The guild which is calling this function.
        connection : AsyncConnection
            An instance of AsyncConnection through which the DB will be accessed.

        Returns
        -------
        bool
            `True` if the word is whitelisted, otherwise `False`.
        """
        # Check server whitelisted
        stmt = select(exists(WhitelistModel).where(
            WhitelistModel.server_id == server_id,
            WhitelistModel.word == word
        ))
        result: CursorResult = await connection.execute(stmt)
        return bool(result.scalar())

    # ---------------------------------------------------------------------------------------------------------------

    async def check_word_status(self, word: str, guild: Guild, languages: list[Language]) -> WordStatus:
        """
        Checks the words status, i.e. if the word is valid, invalid, whitelisted, blacklisted.

        Note that whitelist has higher priority than blacklist.

        Parameters
        ----------
        word : str
            The word that is to be checked.
        guild : Guild
            The guild which is calling this function.
        languages: list[Language]
            The languages configured by the calling guild.

        Returns
        -------
        WordStatus
            Status representing the kind of status the word has.
        """
        word = word.lower()

        if len(word) == 1:
            return WordStatus.TOO_SHORT

        valid_languages: list[Language] = [language for language in languages if self.word_matches_pattern(word, language.value)]
        if not valid_languages:
            return WordStatus.NO_LANGUAGE_MATCH

        async with self.bot.db_connection(locked=False) as connection:
            if await self.is_word_whitelisted(word, guild.id, connection):
                return WordStatus.WHITELISTED

            if await self.is_word_blacklisted(word, guild.id, connection):
                return WordStatus.BLACKLISTED

            if await self.is_word_in_cache(word, connection, languages):
                return WordStatus.WORD_EXISTS

        responses: dict[Language, ApiResponse] = await self.query_wiktionary_existence(word, valid_languages)

        # existing in one language wins, otherwise an error in any language makes the result unreliable
        if ApiResponse.WORD_EXISTS in responses.values():
            async with self.bot.db_connection() as connection:
                await self.add_existing_words_to_cache(word, responses, connection)
                await connection.commit()
            return WordStatus.WORD_EXISTS

        if ApiResponse.ERROR in responses.values():
            return WordStatus.ERROR
        return WordStatus.WORD_DOESNT_EXIST

    # ---------------------------------------------------------------------------------------------------------------

    @staticmethod
    def get_current_languages_string(common: CommonCog, server_id: int) -> str:
        """
        Returns the currently enabled languages for a server.

        Parameters
        ----------
        common : CommonCog
            The common cog instance.
        server_id : int
            The ID of the server.

        Returns
        -------
        str
            A formatted string containing the currently enabled languages. This can be directly used in
            Embed descriptions.
        """
        return f'''Currently enabled languages:
{'\n'.join(f'- {language.display_name} (`{language.value.code}`)'
        for language in common.server_configs[server_id].languages)}'''

    # ---------------------------------------------------------------------------------------------------------------

    def health_checks_for_config(self, config: ServerConfig | None, bot_member: Member) -> list[str]:
        items = []
        guild = bot_member.guild

        ready_messages = [f'{game_mode.name}: {'✅' if self.is_ready(guild.id, game_mode) else '❌'}'
                          for game_mode in GameMode]
        if not all(self.is_ready(guild.id, game_mode) for game_mode in GameMode):
            ready_messages.append('(a game mode gets ready on the next word in its channel, '
                                  'or when the startup rejoin reaches this server)')
        items.append('Game status ready:\n' + '\n'.join(ready_messages) + '\n')

        def permission_check_strings(permissions: Permissions) -> list[str]:
            return [f'Can view channels: {'✅' if permissions.view_channel else '❌'}',
                    f'Can send messages: {'✅' if permissions.send_messages else '❌'}',
                    f'Can view message history: {'✅' if permissions.read_message_history else '❌'}',
                    f'Can add reactions: {'✅' if permissions.add_reactions else '❌'}',
                    f'Can use external emotes: {'✅' if permissions.use_external_emojis else '❌'}']

        guild_permission_messages = ([f'Can manage roles: {'✅' if bot_member.guild_permissions.manage_roles else '❌'}']
                                     + permission_check_strings(bot_member.guild_permissions))

        items.append('Guild permissions:\n' + '\n'.join(guild_permission_messages) + '\n')

        if config is None:
            return items

        for game_mode in GameMode:
            game_state = config.game_state[game_mode]
            if game_state.channel_id is None:
                items.append(f'Channel not set for {game_mode.name}\n')
                continue
            try:
                channel = guild.get_channel(game_state.channel_id)
            except discord.errors.HTTPException:
                channel = None

            if channel is None:
                items.append(f'Could not get channel by ID {game_state.channel_id}\n')
            else:
                channel_permission_messages = permission_check_strings(channel.permissions_for(bot_member))
                items.append(
                    f'Channel permissions ({game_mode.name}):\n' + '\n'.join(channel_permission_messages) + '\n')
        return items

# ====================================================================================================================

class DefinitionEntry(BaseModel):
    definition: str

    @field_validator('definition')
    def sanitize_html(cls, value: str) -> str: # noqa
        return BeautifulSoup(value, 'html.parser').get_text().strip().split('\n')[0]

class Definition(BaseModel):
    definitions: list[DefinitionEntry]
    language: str
    part_of_speech: str

    @field_validator('definitions')
    def filter_empty_definitions(cls, v: list[DefinitionEntry]) -> list[DefinitionEntry]: # noqa
        return [de for de in v if de.definition is not None and len(de.definition) > 0]

    model_config = ConfigDict(
        alias_generator=to_camel
    )

DefinitionResult = RootModel[dict[str, list[Definition]]]


class ApiResponse(Enum):
    WORD_EXISTS = 1
    WORD_DOESNT_EXIST = 0
    ERROR = -1


class WordStatus(Enum):
    TOO_SHORT = 1
    NO_LANGUAGE_MATCH = 2
    WHITELISTED = 3
    BLACKLISTED = 4
    WORD_EXISTS = 5
    WORD_DOESNT_EXIST = 6
    ERROR = 7


async def setup(bot: WordChainBot):
    await bot.add_cog(CommonCog(bot))
