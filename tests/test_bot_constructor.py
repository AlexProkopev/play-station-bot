import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram import Bot
from aiogram.methods import SendMessage

import app.keyboards as kb
from app.multi import registry, routing
from app.multi.handlers import admin_bots_view, admin_created_text, constructor_text, instruction_text, looks_like_token
from app.multi.routing import RoutingBot, pick_target
from app.multi.runtime import MirrorHub
from app.services.users import PERSONAL_BOT_BONUS, UserService

PRIMARY_TOKEN = "100001:" + "A" * 35
MIRROR_TOKEN = "200002:" + "B" * 35
OTHER_TOKEN = "300003:" + "C" * 35


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(registry, "REGISTRY_FILE", os.path.join(self.tmp.name, "shop_bots.json"))
        self.patch.start()

    def tearDown(self) -> None:
        self.patch.stop()
        self.tmp.cleanup()

    def test_register_owner_and_deactivate(self) -> None:
        ok, _ = registry.register(42, "owner", 200002, "mirror_bot", MIRROR_TOKEN)
        self.assertTrue(ok)
        row = registry.get_owner_bot(42)
        self.assertEqual(row["bot_username"], "mirror_bot")
        self.assertNotIn("bot_token", row)
        self.assertEqual([item["bot_token"] for item in registry.list_active()], [MIRROR_TOKEN])

        token = registry.deactivate_owner(42)
        self.assertEqual(token, MIRROR_TOKEN)
        self.assertEqual(registry.list_active(), [])
        self.assertFalse(registry.get_owner_bot(42)["is_active"])

    def test_same_bot_cannot_be_taken_by_another_owner(self) -> None:
        registry.register(42, "owner", 200002, "mirror_bot", MIRROR_TOKEN)
        ok, note = registry.register(77, "thief", 200002, "mirror_bot", MIRROR_TOKEN)
        self.assertFalse(ok)
        self.assertIn("другим", note)

    def test_owner_keeps_one_bot(self) -> None:
        registry.register(42, "owner", 200002, "mirror_bot", MIRROR_TOKEN)
        registry.register(42, "owner", 300003, "second_bot", OTHER_TOKEN)
        self.assertEqual([item["bot_token"] for item in registry.list_active()], [OTHER_TOKEN])
        self.assertEqual(len(registry.list_for_admin()), 1)

    def test_admin_notice_has_bot_username(self) -> None:
        registry.register(42, "owner", 200002, "mirror_bot", MIRROR_TOKEN)
        text = admin_created_text(42, "owner", "mirror_bot", bonus=PERSONAL_BOT_BONUS)
        self.assertIn("Создан новый бот", text)
        self.assertIn("@mirror_bot", text)
        self.assertIn("@owner", text)
        self.assertIn("42", text)
        self.assertIn("Созданные боты", text)
        self.assertIn("500", text)
        self.assertNotIn(MIRROR_TOKEN, text)

    def test_personal_bot_bonus_is_paid_once(self) -> None:
        from app.services import users as users_module

        with tempfile.TemporaryDirectory() as temp_dir:
            users_file = os.path.join(temp_dir, "users_db.json")
            with patch.object(users_module, "USERS_FILE", users_file), patch.object(
                users_module.PostgresDocumentStore, "is_enabled", return_value=False
            ):
                UserService.reset_runtime_cache()
                first = UserService.grant_personal_bot_bonus(42)
                second = UserService.grant_personal_bot_bonus(42)
                UserService.reset_runtime_cache()
        self.assertTrue(first["granted"])
        self.assertEqual(first["credited"], 500)
        self.assertEqual(first["balance"], 500)
        self.assertFalse(second["granted"])
        self.assertEqual(second["credited"], 0)
        self.assertEqual(second["balance"], 500)

    def test_admin_bots_list_shows_everyone_without_tokens(self) -> None:
        registry.register(42, "owner", 200002, "mirror_bot", MIRROR_TOKEN)
        registry.register(77, "", 300003, "second_bot", OTHER_TOKEN)
        registry.deactivate_owner(77)
        text, markup = admin_bots_view(0)
        self.assertIn("@mirror_bot", text)
        self.assertIn("@second_bot", text)
        self.assertIn("Активных: <b>1</b>", text)
        self.assertNotIn(MIRROR_TOKEN, text)
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("adm_botoff_42_0", callbacks)
        self.assertNotIn("adm_botoff_77_0", callbacks)
        self.assertIn("admin_back_main", callbacks)

    def test_admin_bots_list_paginates(self) -> None:
        for index in range(12):
            token = f"{400000 + index}:" + "D" * 35
            registry.register(1000 + index, f"user{index}", 400000 + index, f"bot{index}_bot", token)
        text, markup = admin_bots_view(1)
        self.assertIn("@bot0_bot", text)
        self.assertNotIn("@bot11_bot", text)
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("adm_bots_0", callbacks)

    def test_created_bot_stays_on_parent_tenant(self) -> None:
        with patch.object(registry, "constructor_tenant", return_value="shop-a"):
            ok, _ = registry.register(42, "owner", 200002, "mirror_bot", MIRROR_TOKEN)
            self.assertTrue(ok)
            self.assertEqual([item["bot_token"] for item in registry.list_active()], [MIRROR_TOKEN])
            self.assertEqual(registry.get_owner_bot(42)["bot_username"], "mirror_bot")
        with patch.object(registry, "constructor_tenant", return_value="shop-b"):
            self.assertEqual(registry.list_active(), [])
            self.assertIsNone(registry.get_owner_bot(42))
            self.assertEqual(registry.list_for_admin(), [])
        with patch.object(registry, "constructor_tenant", return_value="shop-a"):
            self.assertEqual([item["bot_token"] for item in registry.list_active()], [MIRROR_TOKEN])

    def test_legacy_bot_without_tenant_keeps_working(self) -> None:
        registry.register(42, "owner", 200002, "mirror_bot", MIRROR_TOKEN)
        bots = registry._load_file()
        bots[0]["tenant_id"] = ""
        registry._save_file(bots)
        with patch.object(registry, "constructor_tenant", return_value="shop-a"):
            self.assertEqual(registry.list_active(), [])
            self.assertEqual([item["bot_token"] for item in registry.list_unscoped_active()], [MIRROR_TOKEN])
        with patch.object(registry, "constructor_tenant", return_value="shop-b"):
            self.assertEqual(registry.list_active(), [])
            self.assertEqual([item["bot_token"] for item in registry.list_unscoped_active()], [MIRROR_TOKEN])


class RoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        routing.reset()
        self.primary = RoutingBot(token=PRIMARY_TOKEN)
        self.mirror = RoutingBot(token=MIRROR_TOKEN)
        routing.register_bot(self.primary, primary=True)
        routing.register_bot(self.mirror)
        self.last_bot = {555: str(self.mirror.id)}
        self.patches = [
            patch("app.config.ADMIN_IDS", ("999",)),
            patch(
                "app.services.users.UserService.user_last_bot_id",
                side_effect=lambda uid: self.last_bot.get(int(uid)),
            ),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self) -> None:
        for item in self.patches:
            item.stop()
        routing.reset()

    def test_user_of_mirror_is_reached_through_mirror(self) -> None:
        self.assertIs(pick_target(self.primary, 555), self.mirror)
        self.assertIsNone(pick_target(self.mirror, 555))

    def test_admin_notice_stays_in_the_bot_where_it_happened(self) -> None:
        self.assertIsNone(pick_target(self.mirror, 999))
        self.assertIsNone(pick_target(self.primary, 999))

    def test_reply_in_current_chat_is_not_rerouted(self) -> None:
        token = routing._EVENT_CHAT.set((str(self.primary.id), 555))
        try:
            self.assertIsNone(pick_target(self.primary, 555))
        finally:
            routing._EVENT_CHAT.reset(token)

    def test_unknown_user_and_groups_stay_on_current_bot(self) -> None:
        self.assertIsNone(pick_target(self.primary, 123))
        self.assertIsNone(pick_target(self.primary, -100500))

    def test_single_bot_never_routes(self) -> None:
        routing.unregister_bot(self.mirror.id)
        self.assertIsNone(pick_target(self.primary, 555))

    def test_deleted_primary_is_not_used_for_delivery(self) -> None:
        routing.set_primary_alive(False)
        self.assertIsNone(pick_target(self.mirror, 999))
        self.assertIs(pick_target(self.primary, 555), self.mirror)

    def test_fsm_bot_id_follows_user(self) -> None:
        self.assertEqual(routing.bot_id_for_user(555, self.primary.id), self.mirror.id)
        self.assertEqual(routing.bot_id_for_user(123, self.primary.id), self.primary.id)


class RoutingBotCallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        routing.reset()
        self.primary = RoutingBot(token=PRIMARY_TOKEN)
        self.mirror = RoutingBot(token=MIRROR_TOKEN)
        routing.register_bot(self.primary, primary=True)
        routing.register_bot(self.mirror)

    async def asyncTearDown(self) -> None:
        routing.reset()

    async def test_send_goes_out_through_users_bot(self) -> None:
        with patch(
            "app.services.users.UserService.user_last_bot_id", return_value=str(self.mirror.id)
        ), patch("app.config.ADMIN_IDS", ()), patch.object(Bot, "__call__", autospec=True) as call:
            call.return_value = "ok"
            await self.primary(SendMessage(chat_id=555, text="hi"))
        used_bot = call.call_args.args[0]
        self.assertIs(used_bot, self.mirror)


class MirrorHubTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        routing.reset()
        self.primary = RoutingBot(token=PRIMARY_TOKEN)
        routing.register_bot(self.primary, primary=True)
        self.dp = MagicMock()
        self.dp.stop_polling = AsyncMock(side_effect=RuntimeError)
        self.workers_started = []

        def start_workers(bot):
            self.workers_started.append(bot.id)
            return []

        self.hub = MirrorHub(self.dp, self.primary, lambda token: RoutingBot(token=token), start_workers)
        self.hub._leader = True

    async def asyncTearDown(self) -> None:
        await self.hub.close()
        routing.reset()

    async def test_attach_and_detach_mirror(self) -> None:
        with patch.object(RoutingBot, "delete_webhook", new=AsyncMock()):
            self.assertTrue(await self.hub.attach(MIRROR_TOKEN))
        self.assertEqual(self.hub.mirror_tokens(), [MIRROR_TOKEN])
        self.assertIsNotNone(routing.live_bot(200002))
        self.assertEqual(self.workers_started, [200002])
        self.dp.stop_polling.assert_awaited()

        await self.hub.detach(MIRROR_TOKEN)
        self.assertEqual(self.hub.mirror_tokens(), [])
        self.assertIsNone(routing.live_bot(200002))

    async def test_primary_token_is_refused(self) -> None:
        self.assertFalse(await self.hub.attach(PRIMARY_TOKEN))
        self.assertEqual(self.hub.mirror_tokens(), [])

    async def test_deleted_primary_leaves_mirrors_polling(self) -> None:
        with patch.object(RoutingBot, "delete_webhook", new=AsyncMock()):
            await self.hub.attach(MIRROR_TOKEN)
        self.hub._reload_requested = False

        async def probe(token: str) -> bool:
            return token != PRIMARY_TOKEN

        with patch.object(self.hub, "_probe", side_effect=probe):
            alive = await self.hub.refresh_primary()
        self.assertFalse(alive)
        polled = self.hub.poll_bots()
        self.assertEqual([bot.token for bot in polled], [MIRROR_TOKEN])
        self.assertFalse(routing._primary_alive)

    async def test_only_the_leader_polls_a_new_bot(self) -> None:
        follower = MirrorHub(self.dp, self.primary, lambda token: RoutingBot(token=token), None)
        self.assertFalse(await follower.attach(MIRROR_TOKEN))
        self.assertEqual(follower.mirror_tokens(), [])

        with patch("app.multi.runtime.registry.claim_leader", return_value=True), patch(
            "app.multi.runtime.registry.claim_legacy_leader", return_value=False
        ), patch(
            "app.multi.runtime.registry.list_active",
            return_value=[{"bot_token": MIRROR_TOKEN}],
        ), patch.object(follower, "_probe", new=AsyncMock(return_value=True)), patch.object(
            RoutingBot, "delete_webhook", new=AsyncMock()
        ):
            await follower.sync_mirrors()
        self.assertEqual(follower.mirror_tokens(), [MIRROR_TOKEN])
        self.assertTrue(follower.is_leader)
        await follower.close()


class ConstructorUiTests(unittest.TestCase):
    def test_token_format(self) -> None:
        self.assertTrue(looks_like_token(MIRROR_TOKEN))
        self.assertTrue(looks_like_token("  " + MIRROR_TOKEN + " "))
        self.assertFalse(looks_like_token("привет"))
        self.assertFalse(looks_like_token("12345:short"))

    def test_main_menu_has_create_bot(self) -> None:
        buttons = [btn for row in kb.get_main_menu_keyboard().inline_keyboard for btn in row]
        self.assertIn((kb.BTN_CREATE_BOT, "ctor_open"), [(btn.text, btn.callback_data) for btn in buttons])

    def test_admin_panel_has_created_bots(self) -> None:
        buttons = [btn for row in kb.get_admin_keyboard().inline_keyboard for btn in row]
        self.assertIn(("🤖 Созданные боты", "adm_bots_0"), [(btn.text, btn.callback_data) for btn in buttons])

    def test_bonus_is_in_the_offer_not_only_after_the_steps(self) -> None:
        screen = constructor_text(None, offer_bonus=True)
        steps = instruction_text(offer_bonus=True)
        self.assertIn("+500", screen)
        self.assertLess(screen.index("500"), screen.index("BotFather"))
        self.assertIn("+500", steps)
        self.assertLess(steps.index("500"), steps.index("/newbot"))


if __name__ == "__main__":
    unittest.main()
