"""Optional knowledge connector contracts."""

from knowledge.connectors import (
    KnowledgeConnector,
    KnowledgeConnectorHealth,
    KnowledgeConnectorRequest,
    KnowledgeItem,
    KnowledgeSourceKind,
    normalize_knowledge_items,
    sanitize_knowledge_text,
)
from knowledge.context import ConnectorContextBundle, load_connector_context
from knowledge.jira import (
    MANAGED_COMMENT_MARKER,
    JiraClientError,
    JiraCommentPublishResult,
    JiraConnector,
    JiraRestClient,
    extract_jira_issue_keys,
)
from knowledge.linear import (
    LINEAR_GRAPHQL_ENDPOINT,
    MANAGED_LINEAR_COMMENT_MARKER,
    LinearClientError,
    LinearCommentPublishResult,
    LinearConnector,
    LinearGraphqlClient,
    extract_linear_issue_ids,
)
from knowledge.mcp_runtime import McpConnectorRuntime, McpServerHealth, mcp_sdk_available
from knowledge.multi_repo import MultiRepoConnector
from knowledge.outbound_mcp_bridge import (
    OutboundMcpScope,
    ResolvedOutboundMcpServer,
    StreamableHttpOutboundMcpConnector,
    extract_pr_author_login,
    resolve_outbound_mcp_servers,
)
from knowledge.registry import (
    ConnectorHealthResult,
    KnowledgeConnectorRegistry,
    build_connector_registry,
)
from knowledge.relevance import (
    ConnectorRelevanceResult,
    score_connector_items,
)
from knowledge.web_search import McpWebSearchConnector

__all__ = [
    "LINEAR_GRAPHQL_ENDPOINT",
    "MANAGED_COMMENT_MARKER",
    "MANAGED_LINEAR_COMMENT_MARKER",
    "ConnectorContextBundle",
    "ConnectorHealthResult",
    "ConnectorRelevanceResult",
    "JiraClientError",
    "JiraCommentPublishResult",
    "JiraConnector",
    "JiraRestClient",
    "KnowledgeConnector",
    "KnowledgeConnectorHealth",
    "KnowledgeConnectorRegistry",
    "KnowledgeConnectorRequest",
    "KnowledgeItem",
    "KnowledgeSourceKind",
    "LinearClientError",
    "LinearCommentPublishResult",
    "LinearConnector",
    "LinearGraphqlClient",
    "McpConnectorRuntime",
    "McpServerHealth",
    "McpWebSearchConnector",
    "MultiRepoConnector",
    "OutboundMcpScope",
    "ResolvedOutboundMcpServer",
    "StreamableHttpOutboundMcpConnector",
    "build_connector_registry",
    "extract_jira_issue_keys",
    "extract_linear_issue_ids",
    "extract_pr_author_login",
    "load_connector_context",
    "mcp_sdk_available",
    "normalize_knowledge_items",
    "resolve_outbound_mcp_servers",
    "sanitize_knowledge_text",
    "score_connector_items",
]
