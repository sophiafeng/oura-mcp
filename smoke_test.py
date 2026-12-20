import asyncio, datetime as dt
from pathlib import Path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
D=Path(__file__).resolve().parent  # project folder
async def main():
    p=StdioServerParameters(command=f"{D}/with-oura-creds.sh",args=[f"{D}/.venv/bin/python",f"{D}/oura_server.py"])
    async with stdio_client(p) as (r,w), ClientSession(r,w) as s:
        await s.initialize()
        print("tools:",[t.name for t in (await s.list_tools()).tools])
        e=dt.date.today(); b=e-dt.timedelta(days=7)
        res=await s.call_tool("get_sleep",{"start_date":str(b),"end_date":str(e)})
        print("is_error:",res.is_error); [print(c.text) for c in res.content]
asyncio.run(main())
