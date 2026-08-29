"""Modal deployment for the Pipecat voice agent over Twilio Media Streams."""

import modal

app = modal.App("voice-agent")

image = (
    modal.Image.debian_slim(python_version="3.13")
    .pip_install(
        "pipecat-ai[cartesia,deepgram,elevenlabs,openai,runner,silero,webrtc,websocket]==0.0.108",
        "python-dotenv>=1.2.0",
    )
    .add_local_file("bot.py", "/app/bot.py")
    .add_local_file("instrumentation.py", "/app/instrumentation.py")
)


@app.function(
    image=image,
    secrets=[modal.Secret.from_name("voice-agent-secrets")],
    min_containers=1,
    timeout=3600,
    scaledown_window=300,
)
@modal.asgi_app()
def web():
    import sys

    sys.path.insert(0, "/app")

    from fastapi import FastAPI, Request, WebSocket
    from fastapi.responses import PlainTextResponse
    from loguru import logger

    from pipecat.runner.types import WebSocketRunnerArguments

    from bot import bot as run_voice_bot

    fastapi_app = FastAPI()

    @fastapi_app.post("/")
    async def incoming_call(request: Request):
        host = request.headers.get("host", "")
        twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Connect>
    <Stream url="wss://{host}/ws"></Stream>
  </Connect>
  <Pause length="120"/>
</Response>"""
        return PlainTextResponse(content=twiml, media_type="application/xml")

    @fastapi_app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        await websocket.accept()
        logger.info("Twilio WebSocket accepted")
        runner_args = WebSocketRunnerArguments(websocket=websocket)
        await run_voice_bot(runner_args)

    @fastapi_app.get("/")
    async def health():
        return {"status": "ok"}

    return fastapi_app
