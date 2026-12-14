# -*- coding: utf-8 -*-
"""EntityLib SDK：独立实体链指服务。"""
from .service import EntityLibService
from .models import EntityRecord, AliasItem, LinkCandidate

__all__ = ["EntityLibService", "EntityRecord", "AliasItem", "LinkCandidate"]
