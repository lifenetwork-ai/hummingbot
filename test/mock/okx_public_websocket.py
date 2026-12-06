async def acknowledge_public_request(source, socket, request):
    payload = request.payload
    for arg in payload["args"]:
        await source._process_message_for_unknown_channel(
            {"id": payload["id"], "event": payload["op"], "arg": arg}, socket)
