"""API v1 Blueprint registration."""

from __future__ import annotations

from flask import Blueprint

from data_collector.api.v1.admin_ext import admin_ext_bp
from data_collector.api.v1.analytics import analytics_bp
from data_collector.api.v1.audit import audit_bp
from data_collector.api.v1.auth import auth_bp
from data_collector.api.v1.collections import collections_bp
from data_collector.api.v1.counts import counts_bp
from data_collector.api.v1.data_sources import data_sources_bp
from data_collector.api.v1.fulltext import fulltext_bp
from data_collector.api.v1.jobs import jobs_bp
from data_collector.api.v1.keys import keys_bp
from data_collector.api.v1.m11 import m11_bp
from data_collector.api.v1.mcp_access import mcp_access_bp
from data_collector.api.v1.pipelines import pipelines_bp
from data_collector.api.v1.projects import projects_bp
from data_collector.api.v1.record_indexes import record_indexes_bp
from data_collector.api.v1.records import records_bp
from data_collector.api.v1.search_diagnostics import search_diagnostics_bp
from data_collector.api.v1.workspaces import workspaces_bp


def create_v1_blueprint() -> Blueprint:
    v1 = Blueprint("api_v1", __name__, url_prefix="/api/v1")
    v1.register_blueprint(auth_bp)
    v1.register_blueprint(workspaces_bp)
    v1.register_blueprint(projects_bp)
    v1.register_blueprint(pipelines_bp)
    v1.register_blueprint(collections_bp)
    v1.register_blueprint(counts_bp)
    v1.register_blueprint(fulltext_bp)
    v1.register_blueprint(data_sources_bp)
    v1.register_blueprint(search_diagnostics_bp)
    v1.register_blueprint(records_bp)
    v1.register_blueprint(record_indexes_bp)
    v1.register_blueprint(jobs_bp)
    v1.register_blueprint(keys_bp)
    v1.register_blueprint(audit_bp)
    v1.register_blueprint(m11_bp)
    v1.register_blueprint(admin_ext_bp)
    v1.register_blueprint(analytics_bp)
    v1.register_blueprint(mcp_access_bp)
    return v1
