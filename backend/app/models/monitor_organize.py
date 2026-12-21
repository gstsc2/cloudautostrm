"""Episode ordering columns shared by the two existing monitor mappings."""

from sqlalchemy import String, Text
from sqlalchemy.orm import mapped_column

from app.models.monitor_organize_override import MonitorOrganizeOverride
from app.models.monitor_organize_task import MonitorOrganizeTask

# DeclarativeBase attaches columns assigned after class creation to the existing
# Table and Mapper. Both original import paths continue to expose the same classes.
MonitorOrganizeTask.episode_order_mode = mapped_column(String(24), nullable=False, server_default="aired")
MonitorOrganizeTask.tmdb_episode_group_id = mapped_column(String(64), nullable=True)
MonitorOrganizeTask.work_episode_groups_json = mapped_column(Text, nullable=True)
MonitorOrganizeOverride.episode_order_mode = mapped_column(String(24), nullable=True)
MonitorOrganizeOverride.episode_group_id = mapped_column(String(64), nullable=True)
