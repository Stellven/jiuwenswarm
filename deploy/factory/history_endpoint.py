"""Expose the scheduler environment that RSI polls for a retired Studio workspace."""
from fastapi import FastAPI

from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import FactorySchedulerService


app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
app.get('/api/factory/scheduler/environment')(FactorySchedulerService().environment)
