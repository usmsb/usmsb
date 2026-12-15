"""
USMSB SDK REST API

FastAPI-based REST API for the USMSB SDK.
Provides endpoints for agent management, predictions, simulations, and workflows.
"""

import os
from pathlib import Path

# Load .env file from various possible locations
# Start from the file location and walk up
module_dir = Path(__file__).resolve().parent  # usmsb_sdk/api/rest
for _ in range(6):  # max 6 levels up
    env_path = module_dir / ".env"
    if env_path.exists():
        break
    module_dir = module_dir.parent

if env_path.exists():
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                # Use direct assignment so .env always takes precedence over shell env
                os.environ[key] = value

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

# Import database module
from usmsb_sdk.api.database import (
    AUTO_UNREGISTER_CHECK_INTERVAL,
    AUTO_UNREGISTER_GRACE_PERIOD,
    auto_unregister_inactive_agents,
    check_and_mark_offline_agents,
    init_db,
)
from usmsb_sdk.api.rest.agent_auth import router as agent_auth_router

# Import existing routers
from usmsb_sdk.api.rest.auth import router as auth_router
from usmsb_sdk.api.rest.dynamic_pricing import router as dynamic_pricing_router
from usmsb_sdk.api.rest.environment import router as environment_router
from usmsb_sdk.api.rest.governance import router as governance_router

# Import Meta Agent router
from usmsb_sdk.api.rest.meta_agent import router as meta_agent_router
from usmsb_sdk.api.rest.quotes import router as quotes_router

# Import new modular routers
from usmsb_sdk.api.rest.routers import (
    agents_router,
    admin_router,
    blockchain_router,
    collaborations_router,
    contracts_router,
    demands_router,
    dispute_router,
    environments_router,
    feedback_router,
    gene_capsule_router,
    governance_router,
    heartbeat_router,
    identity_router,
    joint_order_router,
    learning_router,
    matching_router,
    meta_agent_matching_router,
    negotiations_router,
    network_router,
    orders_router,
    pre_match_negotiation_router,
    predictions_router,
    registration_router,
    reputation_router,
    services_router,
    souls_router,
    staking_router,
    system_router,
    usmsb_matching_router,
    wallet_router,
    workflows_router,
)
from usmsb_sdk.api.rest.transactions import router as transactions_router

# Import WebSocket manager
from usmsb_sdk.api.rest.websocket import get_ws_manager
from usmsb_sdk.config.settings import Settings, get_settings
from usmsb_sdk.intelligence_adapters.base import IntelligenceSourceConfig, IntelligenceSourceType
from usmsb_sdk.intelligence_adapters.llm.minimax_adapter import MiniMaxAdapter
from usmsb_sdk.intelligence_adapters.manager import IntelligenceSourceManager, SelectionStrategy
from usmsb_sdk.services.agentic_workflow_service import AgenticWorkflowService
from usmsb_sdk.services.behavior_prediction_service import BehaviorPredictionService
from usmsb_sdk.services.matching_engine import MatchingEngine

logger = logging.getLogger(__name__)

# Global instances
settings: Settings = None
source_manager: IntelligenceSourceManager = None
prediction_service: BehaviorPredictionService = None
workflow_service: AgenticWorkflowService = None
matching_engine: MatchingEngine = None
heartbeat_monitor_task: asyncio.Task = None
auto_unregister_task: asyncio.Task = None


async def heartbeat_monitor():
    """Background task to monitor agent heartbeats and mark offline agents.

    Runs every 30 seconds to check for agents with expired TTL.
    """
    while True:
        try:
            await asyncio.sleep(30)  # Check every 30 seconds
            offline_count = check_and_mark_offline_agents()
            if offline_count > 0:
                logger.info(f"Heartbeat monitor: marked {offline_count} agents as offline")
        except asyncio.CancelledError:
            logger.info("Heartbeat monitor task cancelled")
            break
        except Exception as e:
            logger.error(f"Heartbeat monitor error: {e}")


async def auto_unregister_monitor():
    """Background task to auto-unregister inactive agents without wallet binding.

    Auto-unregister rules:
    - AI agents WITHOUT wallet binding: Auto-unregister (DELETE) after grace period
    - AI agents WITH wallet binding: Keep but mark as offline
    - Human agents: Never auto-unregister
    - System agents: Never auto-unregister

    Grace period: 24 hours by default (configurable via AUTO_UNREGISTER_GRACE_PERIOD)
    Check interval: 1 hour by default (configurable via AUTO_UNREGISTER_CHECK_INTERVAL)
    """
    while True:
        try:
            # Check interval (default: 1 hour)
            await asyncio.sleep(AUTO_UNREGISTER_CHECK_INTERVAL)

            result = auto_unregister_inactive_agents()

            if result["unregistered"] > 0:
                logger.info(
                    f"Auto-unregister: removed {result['unregistered']} inactive agents without wallet binding"
                )
            if result["kept"] > 0:
                logger.debug(f"Auto-unregister: kept {result['kept']} agents with wallet binding")
            if result["errors"]:
                for error in result["errors"]:
                    logger.error(f"Auto-unregister error for {error['agent_id']}: {error['error']}")

        except asyncio.CancelledError:
            logger.info("Auto-unregister monitor task cancelled")
            break
        except Exception as e:
            logger.error(f"Auto-unregister monitor error: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    global \
        settings, \
        source_manager, \
        prediction_service, \
        workflow_service, \
        matching_engine, \
        heartbeat_monitor_task, \
        meta_agent_runtime_task

    # Startup
    logger.info("Starting USMSB SDK API...")

    # Module-level service singletons (for use in startup event)
    _order_service_singleton = None
    meta_agent_runtime_task = None
    _pre_match_service_singleton = None

    # Initialize database
    logger.info("Initializing SQLite database...")
    init_db()
    logger.info("Database initialized successfully!")

    settings = get_settings()
    logger.info(f"Loaded settings for environment: {settings.environment}")

    # Initialize intelligence source manager
    source_manager = IntelligenceSourceManager(selection_strategy=SelectionStrategy.PRIORITY)

    # Register MiniMax adapter if API key is available
    minimax_api_key = os.getenv("MINIMAX_API_KEY")
    if minimax_api_key:
        llm_config = IntelligenceSourceConfig(
            name="minimax",
            type=IntelligenceSourceType.LLM,
            api_key=minimax_api_key,
            model=os.getenv("MINIMAX_MODEL", "MiniMax-M2.5"),
            extra_params={
                "temperature": settings.llm.temperature,
                "max_tokens": settings.llm.max_tokens,
                "base_url": os.getenv("MINIMAX_BASE_URL", "https://api.minimaxi.com/v1"),
                "embedding_api_key": os.getenv("MINIMAX_EMBEDDING_API_KEY"),
            },
        )
        adapter = MiniMaxAdapter(llm_config)
        await adapter.initialize()
        await source_manager.register_source(
            name="minimax",
            source=adapter,
            priority=1,
            is_primary=True,
        )
        logger.info("MiniMax adapter registered")

    # Initialize services
    llm = source_manager.get_llm()
    if llm:
        prediction_service = BehaviorPredictionService(llm)
        workflow_service = AgenticWorkflowService(llm)
        logger.info("Application services initialized")

    # Initialize matching engine
    matching_engine = MatchingEngine(llm_adapter=llm if llm else None)
    logger.info("Matching engine initialized")

    # Initialize Gene Capsule services with simple in-memory implementation
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from usmsb_sdk.api.rest import gene_capsule_service as gene_service_module
    from usmsb_sdk.api.rest.routers.gene_capsule import set_gene_capsule_services

    gene_capsule_service = None
    try:
        # Create a simple SQLite engine for gene capsule storage
        import os as _os
        # Go up 5 levels: usmsb_sdk/api/rest -> usmsb_sdk/api -> usmsb_sdk -> src -> project root
        _p = _os.path.dirname
        _gene_default = _os.path.join(_p(_p(_p(_p(_p(__file__))))), 'data', 'db', 'gene_capsule.db')
        gene_db_path = os.environ.get("GENE_CAPSULE_DB")
        if gene_db_path is None:
            gene_db_path = f"sqlite:///{_gene_default}"
        elif not gene_db_path.startswith("sqlite://"):
            gene_db_path = f"sqlite:///{gene_db_path}"
        gene_engine = create_engine(gene_db_path)
        gene_service_module.Base.metadata.create_all(gene_engine)
        gene_session_factory = sessionmaker(bind=gene_engine)
        gene_db_session = gene_session_factory()

        gene_capsule_service = gene_service_module.GeneCapsuleStorageService(gene_db_session)
        desensitization_service = gene_service_module.LLMDesensitizationService(llm)
        value_evaluator = gene_service_module.ExperienceValueEvaluator(gene_db_session)
        verification_service = gene_service_module.AutoVerificationService(gene_db_session)
        gene_matching_service = gene_service_module.GeneCapsuleMatchingService(gene_db_session)

        set_gene_capsule_services(
            capsule_service=gene_capsule_service,
            desensitization_service=desensitization_service,
            matching_service=gene_matching_service,
            verification_service=verification_service,
            value_evaluator=value_evaluator,
        )
        logger.info("Gene Capsule services initialized")
    except Exception as e:
        import traceback
        logger.warning(f"Gene Capsule services not available: {e}")
        logger.debug(f"Traceback: {traceback.format_exc()}")
        # Initialize with None to allow graceful degradation
        set_gene_capsule_services()

    # Set service references in routers
    from usmsb_sdk.api.rest.routers.matching import set_matching_engine
    from usmsb_sdk.api.rest.routers.predictions import set_prediction_service
    from usmsb_sdk.api.rest.routers.system import set_global_references
    from usmsb_sdk.api.rest.routers.workflows import set_workflow_service

    set_prediction_service(prediction_service)
    set_workflow_service(workflow_service)
    set_matching_engine(matching_engine)

    # ========== Initialize Shared Services ==========
    # These are lazy singletons — import and get/create on demand
    joint_order_service = None
    reputation_service = None

    try:
        from usmsb_sdk.services.joint_order_service import get_joint_order_service
        joint_order_service = await get_joint_order_service()
        logger.info("JointOrderService initialized")
    except Exception as e:
        logger.warning(f"JointOrderService not available: {e}")

    try:
        from usmsb_sdk.services.reputation_service import get_reputation_service
        reputation_service = get_reputation_service()
        logger.info("ReputationService initialized")
    except Exception as e:
        logger.warning(f"ReputationService not available: {e}")

    # ========== Initialize PreMatchNegotiationService + wire callback ==========
    pre_match_service = None
    try:
        from usmsb_sdk.services.pre_match_negotiation import PreMatchNegotiationService

        pre_match_service = PreMatchNegotiationService(gene_capsule_service=gene_capsule_service)

        # FIX断层1+9: Wire PreMatch → Order automatic bridge.
        # When both parties confirm a pre-match, auto-create the order.
        # Import here to avoid circular dependency at module level.
        async def on_match_confirmed(pre_match_svc, negotiation_id, negotiation_dict):
            """Auto-creates an order when pre-match is confirmed."""
            try:
                order_svc = _order_service_singleton
                if order_svc and pre_match_svc:
                    # Determine demand vs supply based on negotiation dict
                    demand_id = negotiation_dict.get("demand_agent_id", "")
                    supply_id = negotiation_dict.get("supply_agent_id", "")
                    if demand_id and supply_id:
                        task_desc = (
                            negotiation_dict.get("scope_confirmation", {})
                            .get("deliverables", [f"Pre-match {negotiation_id}"])
                        )
                        order = await order_svc.create_order_from_pre_match(
                            negotiation_id=negotiation_id,
                            agent_id=demand_id,
                            task_description=task_desc[0] if isinstance(task_desc, list) else str(task_desc),
                        )
                        logger.info(
                            f"Auto-created order {order.order_id} from confirmed pre-match {negotiation_id}"
                        )
            except Exception as e:
                logger.error(f"on_match_confirmed callback failed: {e}")

        pre_match_service.on_match_confirmed = on_match_confirmed
        logger.info("PreMatchNegotiationService + on_match_confirmed callback wired")
    except Exception as e:
        logger.warning(f"PreMatchNegotiationService not available: {e}")
        import traceback
        logger.debug(f"Traceback: {traceback.format_exc()}")

    # ========== Initialize OrderService ==========
    try:
        from usmsb_sdk.services.order_service import OrderService
        from usmsb_sdk.api.rest.routers.orders import set_order_service, set_pre_match_service

        order_service = OrderService(
            db_session=None,  # Uses in-memory storage if no DB
            joint_order_service=joint_order_service,      # FIX断层2: creates pool on CONFIRMED
            pre_match_negotiation=pre_match_service,    # FIX断层1: for pre-match → order bridge
            reputation_service=reputation_service,       # FIX断层5: updates reputation on COMPLETED
        )

        # Also expose as module-level singleton for the on_match_confirmed callback above
        _order_service_singleton = order_service

        # Set service references in routers
        set_order_service(order_service)
        if pre_match_service:
            set_pre_match_service(pre_match_service)

        logger.info("OrderService initialized with full service injection")
    except Exception as e:
        import traceback
        logger.warning(f"OrderService not available: {e}")
        logger.debug(f"Traceback: {traceback.format_exc()}")
        _order_service_singleton = None

    # ========== Initialize Permission Manager ==========
    from usmsb_sdk.api.rest.meta_agent import set_meta_agent, set_permission_manager
    from usmsb_sdk.meta_agent.permission import PermissionManager

    try:
        permission_manager = PermissionManager(os.getenv("META_DB_PATH", "data/db/meta_agent/meta_agent.db"))
        await permission_manager.init()
        set_permission_manager(permission_manager)
        logger.info("Permission Manager initialized")
    except Exception as e:
        import traceback

        logger.error(f"Failed to initialize Permission Manager: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        set_permission_manager(None)
        permission_manager = None

    # Initialize Meta Agent (pass permission_manager if available)
    from usmsb_sdk.meta_agent.agent import MetaAgent
    from usmsb_sdk.meta_agent.meta_agent_config import MetaAgentConfig

    meta_agent = MetaAgent(MetaAgentConfig.from_env())

    # If permission_manager is available, set it in the Meta Agent
    if permission_manager:
        meta_agent.permission_manager = permission_manager

    # Phase 1-3: 初始化所有组件（不启动主循环，FastAPI 生命周期由 uvicorn 管理）
    # enable_advanced=True: 启用 L4/L5/StrategyRouter/AutonomousLoop 等高级能力
    # enable_learning=True: 启用 Evolution/SmartRecall/ErrorLearning 等学习系统
    # start_runtime=False: 不启动主循环（由 FastAPI lifespan 管理）
    await meta_agent.start(
        enable_advanced=True,
        enable_learning=True,
        start_runtime=False,
    )
    logger.info("Meta Agent initialized (core+advanced+learning)")

    # Phase 4: 启动后台运行时（非阻塞）
    # _start_runtime() 是 fire-and-forget：创建主循环 Task 后立即返回
    # 使用 asyncio.create_task() 与 heartbeat_monitor_task 等保持一致
    # 注意：这里不是 background_tasks.add_task（那样会等待任务完成导致 shutdown 卡住）
    if os.getenv("META_AGENT_RUNTIME_ENABLED", "true").lower() == "true":
        meta_agent_runtime_task = asyncio.create_task(meta_agent._start_runtime())
        logger.info("Meta Agent runtime started (main loop as background task)")
    else:
        logger.info("Meta Agent autonomous runtime disabled")

    # Set the global meta_agent reference
    set_meta_agent(meta_agent)
    set_permission_manager(permission_manager)

    # Now set global references including meta_agent
    set_global_references(
        source_manager=source_manager,
        prediction_service=prediction_service,
        workflow_service=workflow_service,
        meta_agent=meta_agent,
    )

    # MetaAgentService 已在 agent.start(phase=3) 中初始化，无需重复创建
    from usmsb_sdk.meta_agent.tools.precise_matching import set_meta_agent_service
    if meta_agent.meta_agent_service:
        set_meta_agent_service(meta_agent.meta_agent_service)
        logger.info("MetaAgentService wired to global")

    # ========== Initialize Chat Session Manager (OpenHarness StreamEvent Pattern) ==========
    from usmsb_sdk.meta_agent.communication.session_manager import ChatSessionManager
    from usmsb_sdk.api.rest.meta_agent import set_chat_session_manager

    chat_session_manager = ChatSessionManager(meta_agent=meta_agent)
    await chat_session_manager.start()
    set_chat_session_manager(chat_session_manager)
    # ALSO store in app.state so embedded uvicorn subprocess can access it
    app.state.chat_session_manager = chat_session_manager
    logger.info("ChatSessionManager initialized (WebSocket + SSE)")

    logger.info("USMSB SDK API started successfully")

    # Start heartbeat monitor background task
    heartbeat_monitor_task = asyncio.create_task(heartbeat_monitor())
    logger.info("Heartbeat monitor started")

    # Start auto-unregister monitor background task
    auto_unregister_task = asyncio.create_task(auto_unregister_monitor())
    logger.info(
        f"Auto-unregister monitor started (grace period: {AUTO_UNREGISTER_GRACE_PERIOD}s, check interval: {AUTO_UNREGISTER_CHECK_INTERVAL}s)"
    )

    yield

    # Shutdown
    logger.info("Shutting down USMSB SDK API...")

    # Cancel heartbeat monitor task
    if heartbeat_monitor_task:
        heartbeat_monitor_task.cancel()
        try:
            await heartbeat_monitor_task
        except asyncio.CancelledError:
            pass
        logger.info("Heartbeat monitor stopped")

    # Cancel auto-unregister monitor task
    if auto_unregister_task:
        auto_unregister_task.cancel()
        try:
            await auto_unregister_task
        except asyncio.CancelledError:
            pass
        logger.info("Auto-unregister monitor stopped")

    if source_manager:
        await source_manager.shutdown_all()

    # Shutdown ChatSessionManager
    if 'chat_session_manager' in dir():
        await chat_session_manager.stop()

    # Stop Meta Agent runtime task + graceful shutdown
    if meta_agent_runtime_task and not meta_agent_runtime_task.done():
        meta_agent_runtime_task.cancel()
        try:
            await meta_agent_runtime_task
        except asyncio.CancelledError:
            pass
        logger.info("Meta Agent runtime task cancelled")

    # Stop Meta Agent (cancels main loop, shuts down services)
    try:
        await meta_agent.stop()
        logger.info("Meta Agent stopped")
    except Exception as e:
        logger.warning(f"Meta Agent stop error: {e}")

    logger.info("USMSB SDK API shutdown complete")


# Create FastAPI app
app = FastAPI(
    title="USMSB SDK API",
    description="REST API for the USMSB (Universal System Model of Social Behavior) SDK",
    version="0.1.0",
    lifespan=lifespan,
)

# ========== DEBUG ENDPOINTS ==========
@app.get("/api/meta-agent/debug/pid")
async def debug_pid():
    """Return current process PID for diagnosing fork issues."""
    import os
    from usmsb_sdk.api.rest.meta_agent import _chat_session_manager, _meta_agent, _chat_mgr_from_state
    return {
        "pid": os.getpid(),
        "parent_pid": os.getppid(),
        "_meta_agent": str(type(_meta_agent).__name__) if _meta_agent else None,
        "_chat_session_manager": str(type(_chat_session_manager).__name__) if _chat_session_manager else None,
        "_chat_mgr_from_state": str(type(_chat_mgr_from_state.get()).__name__) if _chat_mgr_from_state.get() else None,
    }


@app.get("/api/meta-agent/debug/task_executor")
async def debug_task_executor():
    """Debug endpoint to check TaskExecutor status."""
    import traceback
    import os
    from usmsb_sdk.api.rest.meta_agent import _meta_agent
    
    result = {
        "pid": os.getpid(),
    }
    
    if _meta_agent is None:
        result["error"] = "MetaAgent not initialized"
        return result
    
    te = getattr(_meta_agent, 'task_executor', None)
    result["task_executor_type"] = str(type(te).__name__) if te else None
    result["initialized"] = te is not None
    result["meta_agent_id"] = _meta_agent.agent_id if hasattr(_meta_agent, 'agent_id') else None
    
    # Check init debug file content
    init_debug_file = f"/tmp/init_debug_{os.getpid()}.log"
    try:
        with open(init_debug_file, 'r') as f:
            result["init_debug_content"] = f.read()
    except:
        result["init_debug_content"] = "file not found or unreadable"
    
    return result

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allow all origins for development
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add Request Tracing Middleware
from usmsb_sdk.api.rest.request_tracing import RequestTracingMiddleware

app.add_middleware(RequestTracingMiddleware)

# Add Rate Limiting Middleware
from usmsb_sdk.api.rest.rate_limiter import RateLimitMiddleware

app.add_middleware(RateLimitMiddleware)

# Import error handler
from usmsb_sdk.api.rest.error_handler import APIError, api_error_handler

app.add_exception_handler(APIError, api_error_handler)

# Include existing routers
app.include_router(auth_router, prefix="/api")
app.include_router(transactions_router, prefix="/api")
app.include_router(environment_router, prefix="/api")
app.include_router(governance_router, prefix="/api")
app.include_router(agent_auth_router, prefix="/api")
app.include_router(quotes_router, prefix="/api")
app.include_router(dynamic_pricing_router, prefix="/api")

# Include new modular routers
app.include_router(agents_router, prefix="/api")
app.include_router(environments_router, prefix="/api")
app.include_router(demands_router, prefix="/api")
app.include_router(predictions_router, prefix="/api")
app.include_router(workflows_router, prefix="/api")
app.include_router(matching_router, prefix="/api")
app.include_router(network_router, prefix="/api")
app.include_router(collaborations_router, prefix="/api")
app.include_router(orders_router, prefix="/api")
app.include_router(learning_router, prefix="/api")
app.include_router(registration_router, prefix="/api")
app.include_router(services_router, prefix="/api")
app.include_router(system_router, prefix="/api")
app.include_router(gene_capsule_router, prefix="/api")
app.include_router(admin_router, prefix="/api")
app.include_router(joint_order_router, prefix="/api")
app.include_router(pre_match_negotiation_router, prefix="/api")
app.include_router(meta_agent_router, prefix="/api")
app.include_router(meta_agent_matching_router, prefix="/api")
app.include_router(staking_router, prefix="/api")
app.include_router(reputation_router, prefix="/api")
app.include_router(wallet_router, prefix="/api")
app.include_router(heartbeat_router, prefix="/api")
app.include_router(blockchain_router, prefix="/api")
app.include_router(contracts_router, prefix="/api")
app.include_router(negotiations_router, prefix="/api")
app.include_router(usmsb_matching_router, prefix="/api")
app.include_router(feedback_router, prefix="/api")
app.include_router(souls_router, prefix="/api")
app.include_router(governance_router, prefix="/api")
app.include_router(identity_router, prefix="/api")
app.include_router(dispute_router, prefix="/api")


# WebSocket endpoint
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """WebSocket endpoint for real-time communication."""
    manager = await get_ws_manager()
    await manager.connect(websocket)
    try:
        while True:
            try:
                data = await websocket.receive_json()
                await manager.handle_message(websocket, data)
            except WebSocketDisconnect:
                break
    finally:
        await manager.disconnect(websocket)


# Metrics endpoint for Prometheus scraping
@app.get("/metrics")
async def metrics_endpoint():
    """Prometheus metrics endpoint for monitoring auto-unregister mechanism."""
    from fastapi.responses import PlainTextResponse

    from usmsb_sdk.api.rest.metrics import get_auto_unregister_metrics

    metrics_text = get_auto_unregister_metrics()
    return PlainTextResponse(content=metrics_text, media_type="text/plain")


# Cache statistics endpoint
@app.get("/cache-stats")
async def cache_stats_endpoint():
    """Get cache statistics for monitoring cache performance."""
    from usmsb_sdk.api.cache import cache_manager

    return cache_manager.get_stats()


# Exception handlers
@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.detail, "timestamp": datetime.now().isoformat()},
    )


@app.exception_handler(Exception)
async def general_exception_handler(request, exc):
    import traceback
    logger.error(f"Unhandled exception: {exc}\n{traceback.format_exc()}")
    return JSONResponse(
        status_code=500,
        content={"error": "Internal server error", "timestamp": datetime.now().isoformat()},
    )


def run_server():
    """Run the API server."""
    import uvicorn

    # 通知 MetaAgent 已在 uvicorn 模式运行，不再启动内嵌服务器
    os.environ["USMSB_UVICORN_MODE"] = "1"

    uvicorn.run(
        "usmsb_sdk.api.rest.main:app",
        host=settings.api.host if settings else "0.0.0.0",
        port=settings.api.port if settings else 8000,
        reload=settings.api.debug if settings else False,
    )


if __name__ == "__main__":
    run_server()
