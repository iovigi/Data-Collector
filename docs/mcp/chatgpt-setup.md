# ChatGPT

See [setup.md](setup.md) for the full guide; the admin MCP page shows the exact values.

1. Settings → Apps & Connectors → Advanced settings → turn on **Developer mode**.
2. Apps & Connectors → **Create**: name `Data Collector`, MCP server URL `<MCP_PUBLIC_URL>`,
   Authentication **OAuth**. Accept the custom-connector notice, Create, then Connect.
3. Sign in, choose a workspace, tick the individual permissions ChatGPT may use, and select
   **Approve**. Write permissions start unchecked.
   For example, choose `records:write` to create or edit records, or `indexes:manage` to preview
   and confirm MongoDB index changes. Choose `indexes:read` to inspect indexes and plans.
4. In a chat, choose Developer mode from the **+** menu and enable Data Collector.

ChatGPT registers its callback automatically. This can be the stable
`https://chatgpt.com/connector_platform_oauth_redirect` or an app-specific URI under
`https://chatgpt.com/connector/oauth/`. If write choices appear disabled, a deployment administrator
can enable **OAuth write permissions** on the Data Collector MCP page. Reconnect in ChatGPT
to grant different permissions to an existing connection.


For individual records and original file downloads, see [Reading large records and
original files over MCP](large-records.md).
