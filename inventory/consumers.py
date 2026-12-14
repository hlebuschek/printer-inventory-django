from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer


@database_sync_to_async
def _allowed(user, perm):
    return bool(user and user.is_authenticated and user.is_active and user.has_perm(perm))


class InventoryConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        if not await _allowed(self.scope.get("user"), "inventory.access_inventory_app"):
            await self.close()
            return
        await self.channel_layer.group_add("inventory_updates", self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard("inventory_updates", self.channel_name)

    async def inventory_start(self, event):
        # показываем старт опроса
        await self.send_json(event)

    async def inventory_update(self, event):
        # показываем завершение опроса
        await self.send_json(event)
