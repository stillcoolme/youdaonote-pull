#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
手动执行：遍历有道云笔记云端目录，对比本地目录，将「本地存在但云端已删除」的文件
备份到项目 delete/YYYYMMDD/ 目录后，再从本地删除。

用法：
    python3 delete.py           # 预览待删除清单，确认后备份并删除
    python3 delete.py --dry-run # 仅预览，不做任何改动
    python3 delete.py --yes     # 跳过确认，直接备份并删除
"""

import argparse
import logging
import os
import shutil
import sys
import traceback
from datetime import datetime

import requests

import pull
from core import log
from core.common import get_script_directory
from core.image import ATTACH, IMAGES
from pull import YoudaoNotePull

# 云端目录接口单次最多返回 1000 条，达到该值说明结果可能不全，为避免误删而中止
MAX_DIR_ENTRIES = 1000
# 图片 / 附件由 pull.py 从笔记内容中额外下载，不属于云端文件列表，不能当作多余文件删除
RESERVED_DIR_NAMES = {IMAGES, ATTACH}
# 备份根目录名（位于项目根目录下）
BACKUP_ROOT_DIR_NAME = "delete"


def _norm(path):
    """统一转换为规范化的绝对路径，分隔符统一为 /"""
    return os.path.normpath(os.path.abspath(path)).replace("\\", "/")


class YoudaoNoteDelete(object):
    def __init__(self, puller, backup_root_dir):
        self.puller = puller
        self.root_local_dir = _norm(puller.root_local_dir)
        self.backup_root_dir = _norm(backup_root_dir)
        self.backup_dir = _norm(
            os.path.join(self.backup_root_dir, datetime.now().strftime("%Y%m%d"))
        )
        self.cloud_files = set()
        self.cloud_dirs = set()

    def _get_local_file_path(self, file_id, file_name, local_dir, create_time=None):
        """
        按 pull.py 的规则推算云端文件在本地对应的路径
        """
        file_name = self.puller._optimize_file_name(file_name)
        # 与 pull.py 一致：按创建时间给文件名加 yyyyMMdd- 前缀
        if self.puller.prefix_create_date and create_time:
            create_date = datetime.fromtimestamp(create_time).strftime("%Y%m%d")
            prefix = "{}-".format(create_date)
            if not file_name.startswith(prefix):
                name_without_ext, ext = os.path.splitext(file_name)
                file_name = "{}{}{}".format(prefix, name_without_ext, ext)
        youdao_file_suffix = os.path.splitext(file_name)[1]
        file_type = self.puller._judge_type(file_id, youdao_file_suffix)
        if file_type != pull.FileType.OTHER:
            # 笔记类文件本地统一以 .md 结尾
            file_name = "".join([os.path.splitext(file_name)[0], pull.MARKDOWN_SUFFIX])
        return _norm(os.path.join(local_dir, file_name))

    def collect_cloud_entries(self, dir_id, local_dir):
        """
        递归遍历云端目录，收集云端文件对应的本地路径与云端目录路径
        """
        local_dir = _norm(local_dir)
        dir_info = self.puller.youdaonote_api.get_dir_info_by_id(dir_id)
        try:
            entries = dir_info["entries"]
        except KeyError:
            raise KeyError("有道云笔记修改了接口地址，此脚本暂时不能使用！请提 issue")
        if len(entries) >= MAX_DIR_ENTRIES:
            raise RuntimeError(
                "云端目录「{}」返回了 {} 条记录，可能超过接口单次上限，为避免误删已中止。"
                "请先在 config.json 中设置 ydnote_dir 缩小范围后重试".format(
                    local_dir, len(entries)
                )
            )
        if local_dir != self.root_local_dir:
            self.cloud_dirs.add(local_dir)
        for entry in entries:
            file_entry = entry["fileEntry"]
            file_id = file_entry["id"]
            name = file_entry["name"]
            if file_entry["dir"]:
                sub_dir = _norm(os.path.join(local_dir, name))
                self.cloud_dirs.add(sub_dir)
                self.collect_cloud_entries(file_id, sub_dir)
            else:
                create_time = file_entry.get("createTimeForSort")
                self.cloud_files.add(
                    self._get_local_file_path(file_id, name, local_dir, create_time)
                )

    def _should_skip_dir(self, dir_path):
        """跳过图片/附件目录以及备份目录"""
        if os.path.basename(dir_path) in RESERVED_DIR_NAMES:
            return True
        if dir_path == self.backup_root_dir or dir_path == self.backup_dir:
            return True
        return False

    def collect_local_entries(self):
        """
        扫描本地目录，返回 (本地文件绝对路径集合, 本地子目录绝对路径集合)
        """
        local_files = set()
        local_dirs = set()
        for root, dirs, files in os.walk(self.root_local_dir):
            root = _norm(root)
            dirs[:] = [
                d for d in dirs if not self._should_skip_dir(_norm(os.path.join(root, d)))
            ]
            for d in dirs:
                local_dirs.add(_norm(os.path.join(root, d)))
            for name in files:
                local_files.add(_norm(os.path.join(root, name)))
        return local_files, local_dirs

    @staticmethod
    def _unique_backup_path(target_path):
        """备份目标已存在时自动加序号，避免覆盖旧备份"""
        if not os.path.exists(target_path):
            return target_path
        base, ext = os.path.splitext(target_path)
        index = 1
        while True:
            candidate = "{}-{}{}".format(base, index, ext)
            if not os.path.exists(candidate):
                return candidate
            index += 1

    def backup_and_remove(self, local_file_path):
        """
        将文件按原相对目录结构备份到 delete/YYYYMMDD/，校验成功后再删除原文件
        """
        rel_path = os.path.relpath(local_file_path, self.root_local_dir)
        target_path = _norm(os.path.join(self.backup_dir, rel_path))
        target_path = self._unique_backup_path(target_path)
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        shutil.copy2(local_file_path, target_path)
        if os.path.getsize(target_path) != os.path.getsize(local_file_path):
            raise IOError("备份文件大小不一致：{}".format(local_file_path))
        os.remove(local_file_path)
        return target_path

    def remove_empty_dirs(self, local_dirs):
        """清理云端已不存在的本地空目录（不删除根目录与图片/附件目录）"""
        removed = 0
        for dir_path in sorted(
            local_dirs, key=lambda p: (len(p.split("/")), p), reverse=True
        ):
            if dir_path in self.cloud_dirs:
                continue
            if self._should_skip_dir(dir_path) or not os.path.isdir(dir_path):
                continue
            try:
                if not os.listdir(dir_path):
                    os.rmdir(dir_path)
                    removed += 1
                    logging.info("已删除空目录「%s」", dir_path)
            except OSError as error:
                logging.info("删除空目录「%s」失败：%s", dir_path, format(error))
        return removed


def main():
    parser = argparse.ArgumentParser(
        description="对比有道云笔记云端目录，备份并删除本地已不存在的笔记文件"
    )
    parser.add_argument(
        "--yes", "-y", action="store_true", help="跳过交互式确认，直接备份并删除"
    )
    parser.add_argument(
        "--dry-run", "-n", action="store_true", help="仅预览待删除清单，不做任何改动"
    )
    args = parser.parse_args()

    log.init_logging()
    script_dir = os.path.abspath(get_script_directory())
    backup_root_dir = os.path.join(script_dir, BACKUP_ROOT_DIR_NAME)

    try:
        puller = YoudaoNotePull()
        ydnote_dir_id, error_msg = puller.get_ydnote_dir_id()
        if error_msg:
            logging.info(error_msg)
            sys.exit(1)

        deleter = YoudaoNoteDelete(puller, backup_root_dir)
        logging.info("正在遍历云端笔记目录 ...")
        deleter.collect_cloud_entries(ydnote_dir_id, puller.root_local_dir)

        local_files, local_dirs = deleter.collect_local_entries()
        to_delete = sorted(local_files - deleter.cloud_files)
        logging.info(
            "云端文件 %d 个，本地文件 %d 个，待清理 %d 个",
            len(deleter.cloud_files),
            len(local_files),
            len(to_delete),
        )
        if not to_delete:
            logging.info("没有需要删除的文件")
            return

        for file_path in to_delete:
            logging.info("待删除：%s", file_path)

        if args.dry_run:
            logging.info("--dry-run 模式，未做任何改动")
            return

        if not args.yes:
            answer = input(
                "确认将以上 {} 个文件备份到「{}」并从本地删除？[y/N] ".format(
                    len(to_delete), deleter.backup_dir
                )
            )
            if answer.strip().lower() not in ("y", "yes"):
                logging.info("已取消执行")
                return

        os.makedirs(deleter.backup_dir, exist_ok=True)
        success, failed = 0, 0
        for file_path in to_delete:
            try:
                backup_path = deleter.backup_and_remove(file_path)
                logging.info("已备份并删除「%s」->「%s」", file_path, backup_path)
                success += 1
            except Exception as error:
                logging.info("备份并删除「%s」失败：%s", file_path, format(error))
                failed += 1
        empty_removed = deleter.remove_empty_dirs(local_dirs)
        logging.info(
            "执行完成：备份并删除 %d 个文件，失败 %d 个，清理空目录 %d 个。备份目录：%s",
            success,
            failed,
            empty_removed,
            deleter.backup_dir,
        )
        if failed:
            sys.exit(1)
    except requests.exceptions.ProxyError:
        logging.info(
            "请检查网络代理设置；也有可能是调用有道云笔记接口次数达到限制，请等待一段时间后重新运行脚本"
        )
        traceback.print_exc()
        logging.info("已终止执行")
        sys.exit(1)
    except requests.exceptions.ConnectionError:
        logging.info("网络错误，请检查网络是否正常连接。若突然执行中断，可忽略此错误，重新运行脚本")
        traceback.print_exc()
        logging.info("已终止执行")
        sys.exit(1)
    except Exception as err:
        logging.info("Cookies 可能已过期！其他错误：%s", format(err))
        traceback.print_exc()
        logging.info("已终止执行")
        sys.exit(1)


if __name__ == "__main__":
    main()
