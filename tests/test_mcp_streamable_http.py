import asyncio
import threading
import time
import unittest

from router_mcp.http_transport import (
    HttpTransportError, configure, start_server, streamable_http_app,
)


def make_mcp():
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("model-router-test")

    @mcp.tool()
    def add(a: int, b: int) -> int:
        """Add two numbers deterministically."""
        return a + b

    return mcp


class StreamableHttpTests(unittest.TestCase):
    def test_01_loopback_only(self):
        from mcp.server.fastmcp import FastMCP
        with self.assertRaises(HttpTransportError):
            configure(FastMCP("t"), host="0.0.0.0")
        with self.assertRaises(HttpTransportError):
            configure(FastMCP("t"), port=70000)
        app = streamable_http_app(make_mcp(), port=0)
        self.assertTrue(any(getattr(route, "path", None) == "/mcp" for route in app.routes))

    def test_02_real_http_session(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        mcp = make_mcp()
        server = start_server(mcp, port=0)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.time() + 15
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(server.started, "server did not start")
        port = server.servers[0].sockets[0].getsockname()[1]
        try:
            async def scenario():
                async with streamablehttp_client(f"http://127.0.0.1:{port}/mcp") as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        names = [tool.name for tool in tools.tools]
                        result = await session.call_tool("add", {"a": 2, "b": 3})
                        return names, result

            names, result = asyncio.run(scenario())
            self.assertIn("add", names)
            self.assertFalse(result.isError)
            self.assertIn("5", str(result.content))
        finally:
            server.should_exit = True
            thread.join(10)


if __name__ == "__main__":
    unittest.main()
