from bedrock_agentcore.runtime import BedrockAgentCoreApp
from strands import Agent
from strands.models import BedrockModel
from strands.tools.mcp import MCPClient
from mcp import stdio_client, StdioServerParameters
from botocore.config import Config

app = BedrockAgentCoreApp()

@app.entrypoint
def invoke(payload):
    content = payload.get("prompt", "Hello")
    audience = payload.get("audience", "初心者")
    
    # AWS Knowledge MCP Serverを初期化
    mcp = MCPClient(lambda: stdio_client(
        StdioServerParameters(
            command="uvx",
            args=["mcp-proxy", "--transport", "streamablehttp", "https://knowledge-mcp.global.api.aws"]
        )
    ))
    
    # 対象読者別のシステムプロンプト
    system_prompts = {
        "初心者": "あなたは初心者向けのAWS記事要約アシスタントです。既知のAWSサービスには外部ツールを使用せず、新しい・不明なサービスのみツールを使用してください。一度の回答で完結させてください。",
        "中級者": "あなたは中級者向けのAWS記事要約アシスタントです。既知のAWSサービスには外部ツールを使用せず、新しい・不明なサービスのみツールを使用してください。一度の回答で完結させてください。"
    }
    
    # タイムアウトを1800秒（30分）に延長したBedrockModelを作成
    model = BedrockModel(
        boto_client_config=Config(
            read_timeout=1800,
            retries=dict(max_attempts=3, mode="adaptive")
        ),
        model_id="us.anthropic.claude-3-7-sonnet-20250219-v1:0",
        max_tokens=6144,
        temperature=0.1
    )
    
    # MCPクライアントを起動してエージェントを作成・実行
    with mcp:
        agent = Agent(
            model=model,
            system_prompt=system_prompts.get(audience, system_prompts["初心者"]),
            tools=mcp.list_tools_sync()
        )
        
        prompts = {
            "初心者": f"元のタイトルをそのまま使用し、「はじめに」セクションは作らず、直接「### トピック名」から始めてください。専門用語を避けて初心者向けに説明してください。\n\n記事内容: {content}",
            "中級者": f"元のタイトルをそのまま使用し、「はじめに」セクションは作らず、直接「### トピック名」から始めてください。アップデート内容、メリット、導入方法、注意点を中級者向けに説明してください。\n\n記事内容: {content}"
        }
        
        prompt = prompts.get(audience, prompts["初心者"])
        
        result = agent(prompt)
        
    return {"result": result}

if __name__ == "__main__":
    app.run()