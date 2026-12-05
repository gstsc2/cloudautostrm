import logging
import os
import re
import time


logger = logging.getLogger(__name__)

_ARCHIVE_NAME_RE = re.compile(r"\.(zip|rar|7z)$", re.I)
_VIDEO_EXTS = frozenset(
    {
        ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".m4v", ".m2ts", ".ts",
        ".mpeg", ".mpg", ".webm", ".rmvb", ".rm", ".vob", ".iso", ".asf", ".ogv",
    }
)
_MAX_UNARCHIVE_POLLS = 60


class Auto_unarchive:
    default_config = {
        "tips_": "自动云解压(zip|rar|7z)到保存目录，在追剧任务「自动解压」中启用，夸克/UC 需 SVIP 支持",
        "global_enable": False,  # 是否全局开启自动解压
        "max_concurrent": 3,  # 限制同时解压的任务数
    }

    default_task_config = {
        "enable": False,  # 是否自动解压
        "auto_clean": True,  # 是否自动删除原始文件
        "auto_clean_zipdir": True,  # 是否删除占位目录，适用于一次性运行的任务，无须防止重复转存的占位目录
    }

    is_active = True  # 默认全局激活，由任务配置中开启

    def __init__(self, **kwargs):
        self.plugin_name = self.__class__.__name__.lower()
        self.global_enable = False
        self.max_concurrent = 3
        if kwargs:
            for key, _ in self.default_config.items():
                if key in kwargs:
                    setattr(self, key, kwargs[key])

    def _emit(self, emit_line, msg: str) -> None:
        if callable(emit_line):
            try:
                emit_line(msg)
            except Exception as exc:
                logger.debug("auto_unarchive emit_line error: %s", exc)

    def _maybe_tmdb_rename_extracted(self, task: dict, extracted_name: str, fallback_main_name: str) -> str:
        """单文件解压后：若任务关联了 TMDB 且开启兜底重命名，优先按 TMDB 规则命名，否则沿用压缩包主名。"""
        ext = os.path.splitext(str(extracted_name or ""))[1]
        default_target = f"{fallback_main_name}{ext}" if fallback_main_name else str(extracted_name or "")
        if not ext or ext.lower() not in _VIDEO_EXTS:
            return default_target
        tmdb_series_title = str(task.get("tmdb_series_title") or "").strip()
        disable_guessit = bool(task.get("disable_guessit_tmdb_fallback_rename") or False)
        if not tmdb_series_title or disable_guessit:
            return default_target
        try:
            from app.extensions.runtime.guessit_fallback import guessit_media_target

            for probe_name in (str(extracted_name or ""), default_target):
                if not probe_name:
                    continue
                target = guessit_media_target(
                    probe_name,
                    media_type=str(task.get("tmdb_media_type") or "").strip().lower(),
                    tmdb_title=tmdb_series_title,
                    tmdb_year=int(task["tmdb_year"]) if isinstance(task.get("tmdb_year"), int) else None,
                    tv_seasons=task.get("tmdb_tv_seasons") if isinstance(task.get("tmdb_tv_seasons"), list) else None,
                    tv_seasons_full=task.get("tmdb_tv_seasons_full") if isinstance(task.get("tmdb_tv_seasons_full"), list) else None,
                    tv_rename_template=str(task.get("guessit_tmdb_tv_rename_template") or "").strip() or None,
                    movie_rename_template=str(task.get("guessit_tmdb_movie_rename_template") or "").strip() or None,
                    variety_episode_mode=str(task.get("variety_episode_mode") or "").strip() or None,
                    variety_extra_policy=str(task.get("variety_extra_policy") or "").strip().lower() or None,
                    variety_extra_keywords=task.get("variety_extra_keywords") if isinstance(task.get("variety_extra_keywords"), (list, tuple)) else None,
                    global_identify_rules=task.get("global_identify_rules") if isinstance(task.get("global_identify_rules"), list) else None,
                    trace_tag="auto_unarchive",
                )
                if target:
                    return target
        except Exception as exc:
            logger.debug("auto_unarchive tmdb rename skipped %s: %s", extracted_name, exc)
        return default_target

    def run(self, task, **kwargs):
        if task.get("_auto_unarchive_ran"):
            return task

        account = kwargs.get("account")
        tree = kwargs.get("tree")
        emit_line = kwargs.get("emit_line")

        addition = task.get("addition") if isinstance(task.get("addition"), dict) else {}
        extra = task.get("extra") if isinstance(task.get("extra"), dict) else {}
        raw_task_cfg = addition.get(self.plugin_name) if isinstance(addition.get(self.plugin_name), dict) else {}
        task_config = {**self.default_task_config, **raw_task_cfg}
        if extra.get("auto_unzip"):
            task_config["enable"] = True
            if "auto_unzip_clean" in extra:
                task_config["auto_clean"] = bool(extra.get("auto_unzip_clean"))
            if "auto_unzip_clean_dir" in extra:
                task_config["auto_clean_zipdir"] = bool(extra.get("auto_unzip_clean_dir"))

        if str(self.global_enable).lower() != "true":
            if not task_config.get("enable"):
                logger.info(
                    "🟨 [%s] 未启用 auto_unarchive（任务选项 enable=false，且 global_enable 未开启）",
                    task.get("taskname", ""),
                )
                return task

        task["_auto_unarchive_ran"] = True
        self.auto_clean = bool(task_config.get("auto_clean", True))
        self.auto_clean_zipdir = bool(task_config.get("auto_clean_zipdir", True))
        logger.info(
            "📦 [%s] auto_unarchive 启动: enable=%s auto_clean=%s auto_clean_zipdir=%s global_enable=%s",
            task.get("taskname", ""),
            task_config.get("enable"),
            self.auto_clean,
            self.auto_clean_zipdir,
            getattr(self, "global_enable", None),
        )

        try:
            savepath = re.sub(r"/{2,}", "/", f"/{task.get('savepath', '')}")
            savepath_map = getattr(account, "savepath_fid", None)
            default_target_pdir_fid = savepath_map.get(savepath) if isinstance(savepath_map, dict) else None
            if not default_target_pdir_fid and savepath and savepath != "/":
                try:
                    from app.services.monitor_organize import applier as _applier

                    default_target_pdir_fid = _applier.path_to_fid(account, savepath)
                except Exception as exc:
                    logger.debug("auto_unarchive resolve savepath fid failed path=%s: %s", savepath, exc)

            # 获取待解压节点列表（支持根目录与子目录）
            all_zip_nodes = []
            if tree is not None:
                for node in tree.all_nodes():
                    ndata = getattr(node, "data", None)
                    if not isinstance(ndata, dict) or ndata.get("is_dir"):
                        continue
                    candidate_name = str(ndata.get("file_name_re") or ndata.get("file_name") or node.tag or "").strip()
                    if candidate_name and _ARCHIVE_NAME_RE.search(candidate_name) and str(ndata.get("fid") or "").strip():
                        all_zip_nodes.append(node)

            if not all_zip_nodes:
                msg = "未发现压缩包（zip / rar / 7z），跳过云解压"
                logger.info("🟨 [%s] %s", task.get("taskname", ""), msg)
                self._emit(emit_line, f"跳过: {msg}")
                return task

            drive_type = str(
                getattr(account, "DRIVE_TYPE", "") or ("quark" if account.__class__.__name__ == "Quark" else "")
            ).strip().lower()
            if drive_type not in {"quark", "uc"}:
                msg = f"检测到 {len(all_zip_nodes)} 个压缩包，但当前网盘（{drive_type or 'unknown'}）暂不支持云端在线解压（仅夸克 / UC 网盘支持，需 SVIP 权益），已保留原始压缩包"
                logger.warning("⚠️ [%s] %s", task.get("taskname", ""), msg)
                self._emit(emit_line, f"WARN: {msg}")
                return task

            self._emit(
                emit_line,
                f"发现 {len(all_zip_nodes)} 个压缩包，开始提交 {drive_type} 网盘云解压（删原包={self.auto_clean}，删占位目录={self.auto_clean_zipdir}）",
            )

            wait_list = list(all_zip_nodes)
            active_tasks = []
            moves_by_dir: dict[str, list[str]] = {}
            all_cleanup_fids: list[str] = []
            extracted_rel_dirs: set[str] = set()
            extracted_ok_count = 0

            max_conc = max(1, int(getattr(self, "max_concurrent", 3) or 3))
            while wait_list or active_tasks:
                while len(active_tasks) < max_conc and wait_list:
                    node = wait_list.pop(0)
                    ndata = node.data
                    zip_fid = str(ndata["fid"]).strip()
                    node_pdir_fid = str(ndata.get("pdir_fid") or default_target_pdir_fid or "").strip()
                    zip_name = str(ndata.get("file_name_re") or ndata.get("file_name") or node.tag).strip()
                    main_name = os.path.splitext(zip_name)[0]
                    rel_dir = str(ndata.get("relative_dir") or "").strip("/")

                    if not node_pdir_fid:
                        warn_msg = f"缺少目标目录 fid，跳过云解压：{zip_name}"
                        logger.warning("🟨 [%s] %s", task.get("taskname", ""), warn_msg)
                        self._emit(emit_line, f"WARN: {warn_msg}")
                        continue

                    res = account.unarchive(zip_fid, node_pdir_fid)
                    logger.info("  📮 提交解压响应: zip_name=%s response=%s", zip_name, res)
                    if isinstance(res, dict) and res.get("code") == 0:
                        task_id = str((res.get("data") or {}).get("task_id") or "").strip()
                        active_tasks.append(
                            {
                                "task_id": task_id,
                                "zip_fid": zip_fid,
                                "target_pdir_fid": node_pdir_fid,
                                "main_name": main_name,
                                "zip_name": zip_name,
                                "relative_dir": rel_dir,
                                "polls": 0,
                            }
                        )
                        self._emit(emit_line, f"提交云解压: {zip_name}")
                    else:
                        err_msg = str((res or {}).get("message") or "提交失败")
                        logger.warning("  ❌ 提交失败: %s (%s)", zip_name, err_msg)
                        if "concurrent" in err_msg.lower():
                            wait_list.insert(0, node)
                            break
                        self._emit(emit_line, f"WARN: 云解压提交失败 {zip_name}（{err_msg}）")
                    time.sleep(1)

                for p_task in active_tasks[:]:
                    p_task["polls"] += 1
                    q_res = account.query_task(p_task["task_id"]) if p_task["task_id"] else {"code": 0, "data": {}}
                    q_code = q_res.get("code") if isinstance(q_res, dict) else -1
                    if q_code == 0:
                        logger.info("  ✅ 解压完成: %s", p_task["zip_name"])
                        self._emit(emit_line, f"OK: 云解压完成 {p_task['zip_name']}")
                        dir_move_list = moves_by_dir.setdefault(p_task["target_pdir_fid"], [])
                        self._process_files(
                            task,
                            account,
                            p_task,
                            q_res,
                            p_task["target_pdir_fid"],
                            dir_move_list,
                            all_cleanup_fids,
                            emit_line=emit_line,
                        )
                        extracted_ok_count += 1
                        extracted_rel_dirs.add(p_task["relative_dir"])
                        active_tasks.remove(p_task)
                    elif q_code == 1 and p_task["polls"] < _MAX_UNARCHIVE_POLLS:
                        continue
                    else:
                        err_msg = (
                            "轮询超时"
                            if p_task["polls"] >= _MAX_UNARCHIVE_POLLS
                            else str((q_res or {}).get("message") or f"code={q_code}")
                        )
                        logger.warning("  ⚠️ 解压任务异常: %s %s", p_task["zip_name"], err_msg)
                        self._emit(emit_line, f"WARN: 云解压未完成 {p_task['zip_name']}（{err_msg}）")
                        active_tasks.remove(p_task)

                if active_tasks:
                    time.sleep(5)

            move_ok = True
            for dst_dir_fid, fid_list in moves_by_dir.items():
                if not fid_list:
                    continue
                logger.info("🚀 解压完成，移动 %s 个文件至目录 fid=%s", len(fid_list), dst_dir_fid)
                mres = account.move_files(fid_list, dst_dir_fid)
                if not (isinstance(mres, dict) and mres.get("code") == 0):
                    move_ok = False
                    self._emit(emit_line, f"WARN: 移动解压产物失败（{mres}），为防丢失已跳过清理原始压缩包")

            if move_ok and all_cleanup_fids:
                logger.info("🧹 开始批量清理 %s 个原始压缩包/占位目录...", len(all_cleanup_fids))
                if account.delete(all_cleanup_fids):
                    self._emit(emit_line, f"清理完成：已移除 {len(all_cleanup_fids)} 个原始压缩包/占位目录")
                else:
                    logger.warning("🟨 批量清理失败（delete 返回 False）: %s", all_cleanup_fids)
                    self._emit(emit_line, "WARN: 清理原始压缩包/占位目录未成功，请稍后手动检查")

            if extracted_ok_count > 0 and tree is not None:
                prev_dirs = set(getattr(tree, "_changed_relative_dirs", None) or [])
                prev_dirs.update(extracted_rel_dirs)
                setattr(tree, "_changed_relative_dirs", sorted(prev_dirs))

        except Exception as e:
            logger.exception("❌ auto_unarchive 运行异常: %s", e)
            self._emit(emit_line, f"WARN: 自动云解压异常：{e}")
        return task

    def _process_files(self, task, account, p_task, q_res, target_fid, move_list, clean_list, *, emit_line=None):
        """处理解压结果：移动解压出的文件至目标目录、按需重命名单视频文件、清理原压缩包与占位目录。"""
        un_list = (q_res.get("data") or {}).get("unarchive_result", {}).get("list", [])
        if not isinstance(un_list, list):
            un_list = []

        sub_dir_fid = next(
            (i["fid"] for i in un_list if isinstance(i, dict) and p_task["main_name"] == i.get("file_name")),
            None,
        )
        if not sub_dir_fid:
            direct_files = [
                i
                for i in un_list
                if isinstance(i, dict) and not bool(i.get("dir")) and str(i.get("fid") or "").strip()
            ]
            if not direct_files:
                logger.warning(
                    "  ⚠️ 未找到同名解压目录或直出文件: zip_name=%s main_name=%s",
                    p_task["zip_name"],
                    p_task["main_name"],
                )
                return

            if self.auto_clean:
                clean_list.append(p_task["zip_fid"])

            for item in direct_files:
                item_fid = str(item.get("fid") or "").strip()
                item_pdir_fid = str(item.get("pdir_fid") or "").strip()
                if item_fid and item_pdir_fid and target_fid and item_pdir_fid != str(target_fid):
                    move_list.append(item_fid)

            if len(direct_files) == 1:
                item = direct_files[0]
                old_name = str(item.get("file_name") or "")
                new_name = self._maybe_tmdb_rename_extracted(task, old_name, p_task["main_name"])
                if new_name and new_name != old_name:
                    account.rename(item["fid"], new_name)
                    self._emit(emit_line, f"重命名解压产物: {old_name} -> {new_name}")
            return

        if self.auto_clean:
            clean_list.append(p_task["zip_fid"])
            if self.auto_clean_zipdir:
                clean_list.append(sub_dir_fid)
            else:
                account.rename(sub_dir_fid, p_task["zip_name"])
        else:
            clean_list.append(sub_dir_fid)

        ls_res = account.ls_dir(sub_dir_fid)
        items = (ls_res.get("data") or {}).get("list", []) if isinstance(ls_res, dict) else []
        for item in items:
            if isinstance(item, dict) and item.get("fid"):
                move_list.append(item["fid"])

        if len(items) == 1 and isinstance(items[0], dict):
            item = items[0]
            old_name = str(item.get("file_name") or "")
            new_name = self._maybe_tmdb_rename_extracted(task, old_name, p_task["main_name"])
            if new_name and new_name != old_name:
                account.rename(item["fid"], new_name)
                self._emit(emit_line, f"重命名解压产物: {old_name} -> {new_name}")
