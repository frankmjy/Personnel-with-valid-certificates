"""
飞书多维表格与证书查询整合模块
1. 从飞书读取人员信息
2. 封装为Person对象
3. 调用证书查询功能
4. 将查询结果回填到Person对象
"""

import json
import os
import math
import sys
import threading
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import List, Optional, Dict, Any, Callable
from datetime import datetime


def get_runtime_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_outputs_root() -> Path:
    runtime_root = get_runtime_root()
    return runtime_root if runtime_root.name.lower() == "outputs" else runtime_root / "outputs"


RUNTIME_ROOT = get_runtime_root()
OUTPUTS_ROOT = get_outputs_root()

DEFAULT_NO_QUERY_POSITIONS = ("综合管理", "安全&消防工程师", "FOC")


def _normalize_position(value: str) -> str:
    return re.sub(r"\s+", "", str(value or "").replace("＆", "&")).lower()


def _load_no_query_positions() -> tuple:
    raw = os.getenv("CERT_QUERY_SKIP_POSITIONS") or os.getenv(
        "CERT_QUERY_EXCLUDED_POSITIONS"
    )
    if not raw:
        return DEFAULT_NO_QUERY_POSITIONS
    positions = [
        item.strip()
        for item in re.split(r"[,，;；\n]+", raw)
        if item and item.strip()
    ]
    return tuple(positions) or DEFAULT_NO_QUERY_POSITIONS


NO_QUERY_POSITIONS = _load_no_query_positions()
NO_QUERY_POSITION_KEYS = {_normalize_position(position) for position in NO_QUERY_POSITIONS}


def is_no_query_position(position: str) -> bool:
    return _normalize_position(position) in NO_QUERY_POSITION_KEYS

# 导入飞书读取器和证书查询器（兼容包导入和直接运行）
try:
    from .feishu_reader import FeishuTableReader
    from .certificate_query import CertificateQuery
except (ImportError, ValueError):
    from feishu_reader import FeishuTableReader
    from certificate_query import CertificateQuery


@dataclass
class CertificateInfo:
    """证书信息"""

    操作项目: str = ""
    初领日期: str = ""
    有效期开始日期: str = ""
    有效期结束日期: str = ""
    应复审日期: str = ""
    实际复审日期: str = ""
    签发机关: str = ""
    作业类别: str = ""


@dataclass
class Person:
    """人员信息类"""

    # 基本信息（从飞书读取）
    姓名: str = ""
    身份证号: str = ""
    员工工号: str = ""
    岗位: str = ""
    公司名称: str = ""
    用工性质: str = ""

    # 飞书表格中的证书状态
    高压证_到期日期: str = ""
    高压证_应复审日期: str = ""
    高压证_实际复审日期: str = ""
    高压证_截图: str = ""

    低压证_到期日期: str = ""
    低压证_应复审日期: str = ""
    低压证_实际复审日期: str = ""
    低压证_截图: str = ""

    制冷证_到期日期: str = ""
    制冷证_应复审日期: str = ""
    制冷证_实际复审日期: str = ""
    制冷证_截图: str = ""

    登高证_到期日期: str = ""
    登高证_应复审日期: str = ""
    登高证_实际复审日期: str = ""
    登高证_截图: str = ""

    证书是否合规: str = ""
    缺少证书: str = ""
    上岗证件要求: str = ""

    # 查询结果（从网站查询后填入）
    查询状态: str = ""  # success, fail_id, fail_no_data, fail_other, skipped
    查询时间: str = ""
    查询结果: List[Dict] = field(default_factory=list)
    失败原因: str = ""

    # 原始飞书记录ID
    source_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return asdict(self)

    def to_json(self) -> str:
        """转换为JSON字符串"""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)


class IntegratedCertificateSystem:
    """整合的证书查询系统"""

    def __init__(
        self,
        app_id: str = None,
        app_secret: str = None,
        app_token: str = None,
        table_id: str = None,
        concurrent_workers: int = 3,
        user_data_dir: str = None,
        screenshots_dir: str = None,
        result_dir: str = None,
        logger: Callable[[str], None] = None,
    ):
        """
        初始化整合系统

        Args:
            app_id: 飞书应用ID（可选，默认使用feishu_reader中的配置）
            app_secret: 飞书应用密钥（可选）
            app_token: 多维表格Token（可选）
            table_id: 表格ID（可选）
            user_data_dir: Chrome缓存目录（可选，用于隔离）
            screenshots_dir: 截图保存目录（可选，用于隔离）
            logger: 日志回调函数
        """
        # 创建飞书读取器，如果有传入参数则使用传入的参数
        if all([app_id, app_secret, app_token, table_id]):
            self.feishu_reader = FeishuTableReader(
                app_id=app_id,
                app_secret=app_secret,
                app_token=app_token,
                table_id=table_id,
                logger=logger,
            )
        else:
            self.feishu_reader = FeishuTableReader(logger=logger)

        self.certificate_query = None  # 延迟初始化
        self.people: List[Person] = []
        self.available_fields: List[str] = []  # 多维表实际存在的字段
        self.user_data_dir = user_data_dir
        self.screenshots_dir = screenshots_dir
        self.result_dir = result_dir
        self.logger = logger
        self.concurrent_workers = concurrent_workers

    @staticmethod
    def _normalize_field_key(field_name: str) -> str:
        """归一化字段名，兼容连字符/下划线/空格/（新）以及历史错别字。"""
        if not field_name:
            return ""
        normalized = str(field_name).strip()
        normalized = normalized.replace("_", "-").replace(" ", "")
        normalized = normalized.replace("（新）", "").replace("(新)", "")
        normalized = normalized.replace("证证-", "证-")
        normalized = re.sub(r"-+", "-", normalized)
        return normalized

    def _resolve_available_field(self, logical_field_name: str) -> Optional[str]:
        """将逻辑字段名映射到多维表中真实存在的字段名。"""
        if not logical_field_name:
            return None

        candidates = {
            logical_field_name,
            logical_field_name.replace("_", "-"),
            logical_field_name.replace("-", "_"),
        }
        normalized_candidates = {
            self._normalize_field_key(candidate) for candidate in candidates if candidate
        }

        for field_name in self.available_fields:
            if self._normalize_field_key(field_name) in normalized_candidates:
                return field_name
        return None

    def log(self, msg: str):
        """记录日志"""
        if self.logger:
            try:
                self.logger(msg)
            except:
                print(msg)
        else:
            print(msg)

    def load_from_feishu(self) -> List[Person]:
        """从飞书多维表格加载人员信息"""
        self.log("\n========== 第一步：从飞书加载人员信息 ==========")

        # 获取所有记录
        records = self.feishu_reader.read_records()
        if records is None:
            error_detail = getattr(self.feishu_reader, "last_error", "")
            self.log("无法读取飞书表格数据")
            if error_detail:
                self.log(f"飞书读取失败详情: {error_detail}")
            return []

        if not records:
            self.log("飞书表格为空，没有可查询人员")
            return []

        # 获取表格字段信息以进行动态检测
        self.available_fields = self.feishu_reader.list_fields() or []
        self.log(f"检测到表格可用字段: {self.available_fields}")

        # 转换为Person对象
        for record in records:
            fields = record.fields

            # 动态获取字段的辅助逻辑
            def get_field(name, default=""):
                return (
                    str(fields.get(name, default))
                    if name in self.available_fields
                    else default
                )

            person = Person(
                姓名=get_field("姓名"),
                身份证号=get_field("身份证号"),
                员工工号=get_field("员工工号"),
                岗位=get_field("岗位"),
                公司名称=get_field("公司名称"),
                用工性质=get_field("用工性质"),
                证书是否合规=get_field("证书是否合规"),
                缺少证书=get_field("缺少证书"),
                上岗证件要求=get_field("上岗证件要求"),
                source_id=record.record_id,  # 保存record_id用于更新
            )
            self.people.append(person)

        self.log(f"成功加载 {len(self.people)} 条人员信息")
        return self.people

    def query_certificates(
        self,
        max_count: int = None,
        progress_callback: Callable[[List[Person]], None] = None,
    ):
        """查询证书信息"""
        if not self.people:
            self.log("请先调用 load_from_feishu() 加载人员信息")
            return

        self.log("\n========== 第二步：查询证书信息 ==========")

        # 构建查询列表
        people_to_query = self.people[:max_count] if max_count else self.people
        skipped_people = [
            person for person in people_to_query if is_no_query_position(person.岗位)
        ]
        if skipped_people:
            skipped_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for person in skipped_people:
                person.查询状态 = "skipped"
                person.查询时间 = skipped_at
                person.查询结果 = []
                person.失败原因 = "岗位无需查询"
            self.log(
                f"岗位无需查询，已跳过 {len(skipped_people)} 人：{', '.join(NO_QUERY_POSITIONS)}"
            )
            if progress_callback:
                try:
                    progress_callback(self.people)
                except:
                    pass

        queryable_people = [
            person for person in people_to_query if not is_no_query_position(person.岗位)
        ]
        people_list = [
            {"id_number": p.身份证号, "name": p.姓名}
            for p in queryable_people
            if p.身份证号  # 只查询有身份证号的
        ]

        self.log(f"准备查询 {len(people_list)} 人")
        if not people_list:
            self.log("没有需要查询的人员")
            return

        # 快速索引 + 线程安全更新
        people_by_id = {p.身份证号: p for p in queryable_people if p.身份证号}
        update_lock = threading.Lock()

        # 定义内部回调，用于每查完一个人就实时回填并通知前端
        def per_person_cb(record):
            id_num = record.get("id_number")
            person = people_by_id.get(id_num)
            if not person:
                return
            with update_lock:
                person.查询状态 = record.get("status", "")
                person.查询时间 = record.get("query_time") or datetime.now().strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                person.查询结果 = record.get("data", [])
                person.失败原因 = record.get("error", "")

                # 如果成功则填充证书明细
                if person.查询状态 == "success" and person.查询结果:
                    self._fill_certificate_status(person)

                # 触发上层进度回调（通知 server.py，进而通知前端）
                if progress_callback:
                    try:
                        progress_callback(self.people)
                    except:
                        pass

        # 并行策略与限流
        total_people = len(people_list)
        try:
            max_workers = int(self.concurrent_workers or 3)
        except:
            max_workers = 3
        if max_workers < 1:
            max_workers = 1
        if max_workers > 3:
            max_workers = 3
        if total_people > 0 and max_workers > total_people:
            max_workers = total_people

        parallel_enabled = os.getenv("CERT_QUERY_ENABLE_PARALLEL", "").lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if not parallel_enabled and max_workers > 1:
            self.log(
                "并行查询默认关闭：当前并行模式会导致每个浏览器只处理首条，已切换为单浏览器顺序查询。"
            )
            max_workers = 1

        use_parallel = total_people > 1 and max_workers > 1

        # 速率控制：并行默认带抖动延时，避免触发封 IP
        delay_range = None
        if use_parallel:
            try:
                min_delay = float(os.getenv("CERT_QUERY_MIN_DELAY", "0.8"))
                max_delay = float(os.getenv("CERT_QUERY_MAX_DELAY", "1.5"))
                if max_delay < min_delay:
                    min_delay, max_delay = max_delay, min_delay
                delay_range = (min_delay, max_delay)
            except:
                delay_range = (0.8, 1.5)
        else:
            if os.getenv("CERT_QUERY_MIN_DELAY") or os.getenv("CERT_QUERY_MAX_DELAY"):
                try:
                    min_delay = float(os.getenv("CERT_QUERY_MIN_DELAY", "1"))
                    max_delay = float(os.getenv("CERT_QUERY_MAX_DELAY", "1"))
                    if max_delay < min_delay:
                        min_delay, max_delay = max_delay, min_delay
                    delay_range = (min_delay, max_delay)
                except:
                    delay_range = None

        # 执行查询并获取结果文件路径
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        excel_filename = f"证书查询汇总_{timestamp}.xlsx"

        # 构建 Excel / 结果文件路径
        if self.result_dir:
            excel_fullpath = os.path.join(self.result_dir, excel_filename)
            result_fullpath = os.path.join(self.result_dir, f"查询结果_{timestamp}.jsonl")
        else:
            excel_fullpath = excel_filename
            result_fullpath = None  # 让 query 自己处理

        # 并行模式需要明确输出目录以做合并
        if use_parallel and not result_fullpath:
            outputs_dir = str(OUTPUTS_ROOT)
            os.makedirs(outputs_dir, exist_ok=True)
            excel_fullpath = os.path.join(outputs_dir, excel_filename)
            result_fullpath = os.path.join(outputs_dir, f"查询结果_{timestamp}.jsonl")

        result_file = None
        self.certificate_query = None

        def merge_result_files(source_files, target_file):
            if not source_files or not target_file:
                return None
            try:
                with open(target_file, "w", encoding="utf-8") as out_f:
                    for src in source_files:
                        if not src or not os.path.exists(src):
                            continue
                        with open(src, "r", encoding="utf-8") as in_f:
                            for line in in_f:
                                if line.strip():
                                    out_f.write(line if line.endswith("\n") else line + "\n")
                return target_file
            except Exception as e:
                self.log(f"合并结果文件失败: {e}")
                return None

        def collect_excel_rows(result_path):
            success_rows = []
            failed_rows = []
            if not result_path or not os.path.exists(result_path):
                return success_rows, failed_rows
            try:
                with open(result_path, "r", encoding="utf-8") as f:
                    for line in f:
                        if not line.strip():
                            continue
                        record = json.loads(line)
                        if record.get("status") == "success":
                            success_rows.extend(record.get("data", []))
                        else:
                            failed_rows.append(
                                {
                                    "姓名": record.get("name", ""),
                                    "证件号码": record.get("id_number", ""),
                                    "失败原因": record.get("error", ""),
                                    "查询时间": record.get("query_time", ""),
                                }
                            )
            except Exception as e:
                self.log(f"读取结果文件失败: {e}")
            return success_rows, failed_rows

        def save_excel_from_rows(success_rows, failed_rows, excel_path):
            if not success_rows and not failed_rows:
                return None
            try:
                import pandas as pd

                if excel_path:
                    excel_dir = os.path.dirname(excel_path)
                    if excel_dir:
                        os.makedirs(excel_dir, exist_ok=True)

                with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
                    if success_rows:
                        df_success = pd.DataFrame(success_rows)
                        if "姓名" in df_success.columns and "操作项目" in df_success.columns:
                            df_success.drop_duplicates(
                                subset=["姓名", "操作项目"], keep="first", inplace=True
                            )
                        df_success.to_excel(writer, sheet_name="查询成功结果", index=False)
                    if failed_rows:
                        df_failed = pd.DataFrame(failed_rows)
                        df_failed.to_excel(writer, sheet_name="查询失败记录", index=False)
                return excel_path
            except Exception as e:
                self.log(f"保存 Excel 失败: {e}")
                return None

        try:
            if not use_parallel:
                # 单线程模式
                self.certificate_query = CertificateQuery(
                    user_data_dir=self.user_data_dir,
                    screenshots_dir=self.screenshots_dir,
                    logger=self.logger,
                )

                result_file, excel_file = self.certificate_query.run_batch_with_results(
                    people_list,
                    per_person_callback=per_person_cb,
                    excel_filename=excel_fullpath,
                    result_file_path=result_fullpath,
                    delay_range=delay_range,
                )
                self.last_excel_file = excel_file  # 保存文件名以便返回
            else:
                # 并行模式：分片 + 多浏览器
                self.log(f"启用并行查询: {max_workers} 个浏览器")

                result_dir = (
                    os.path.dirname(result_fullpath)
                    if result_fullpath
                    else str(OUTPUTS_ROOT)
                )
                os.makedirs(result_dir, exist_ok=True)

                base_cache_root = self.user_data_dir
                if not base_cache_root:
                    base_cache_root = str(RUNTIME_ROOT / "chrome_cache")
                os.makedirs(base_cache_root, exist_ok=True)

                chunk_size = max(1, math.ceil(total_people / max_workers))
                chunks = [
                    people_list[i : i + chunk_size]
                    for i in range(0, total_people, chunk_size)
                ]

                def run_chunk(chunk, worker_idx):
                    worker_cache_dir = os.path.join(base_cache_root, f"worker_{worker_idx}")
                    os.makedirs(worker_cache_dir, exist_ok=True)
                    worker_result_file = os.path.join(
                        result_dir, f"查询结果_{timestamp}_w{worker_idx}.jsonl"
                    )
                    cq = CertificateQuery(
                        user_data_dir=worker_cache_dir,
                        screenshots_dir=self.screenshots_dir,
                        logger=self.logger,
                    )
                    try:
                        cq.run_batch_with_results(
                            chunk,
                            per_person_callback=per_person_cb,
                            excel_filename=None,
                            result_file_path=worker_result_file,
                            delay_range=delay_range,
                            enable_excel=False,
                        )
                        return worker_result_file
                    finally:
                        try:
                            cq.close()
                        except:
                            pass

                worker_files = []
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = [
                        executor.submit(run_chunk, chunk, idx)
                        for idx, chunk in enumerate(chunks)
                    ]
                    for fut in as_completed(futures):
                        try:
                            rf = fut.result()
                            if rf:
                                worker_files.append(rf)
                        except Exception as e:
                            self.log(f"并行 worker 执行失败: {e}")

                if result_fullpath:
                    result_file = merge_result_files(worker_files, result_fullpath)
                elif worker_files:
                    result_file = worker_files[0]

                # 统一生成 Excel
                if result_file and os.path.exists(result_file):
                    success_rows, failed_rows = collect_excel_rows(result_file)
                    excel_file = save_excel_from_rows(
                        success_rows, failed_rows, excel_fullpath
                    )
                    if excel_file:
                        self.last_excel_file = excel_file
        except Exception as e:
            self.log(f"查询过程发生异常: {e}")
        finally:
            # 确保浏览器被关闭
            if self.certificate_query:
                try:
                    self.certificate_query.close()
                except:
                    pass

        # 从临时文件读取结果并回填到Person对象
        if result_file and os.path.exists(result_file):
            results = {}
            with open(result_file, "r", encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        record = json.loads(line)
                        results[record["id_number"]] = record

            for person in people_to_query:
                if person.身份证号 in results:
                    result = results[person.身份证号]
                    person.查询状态 = result.get("status", "")
                    person.查询时间 = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    person.查询结果 = result.get("data", [])
                    person.失败原因 = result.get("error", "")

                    # 解析查询结果，填充证书状态
                    if person.查询状态 == "success" and person.查询结果:
                        self._fill_certificate_status(person)

            self.log(f"\n查询完成，结果已从临时文件读取并回填")
            # 清理：结果已读取，不再需要内存中的results
            del results
        else:
            self.log(f"\n查询完成，未找到结果文件")

    def _fill_certificate_status(self, person: Person):
        """
        解析查询结果，填充证书到期日期、复审日期和截图信息

        映射关系：
        - "低压电工作业" -> "低压证"
        - "高压电工作业" -> "高压证"
        - "制冷与空调设备运行操作作业" -> "制冷证"
        - "高处安装、维护、拆除作业" -> "登高证"
        """
        # 操作项目到证书类型的映射
        # (到期日期, 应复审日期, 实际复审日期, 截图字段)
        cert_mapping = {
            "低压电工作业": (
                "低压证_到期日期",
                "低压证_应复审日期",
                "低压证_实际复审日期",
                "低压证_截图",
            ),
            "高压电工作业": (
                "高压证_到期日期",
                "高压证_应复审日期",
                "高压证_实际复审日期",
                "高压证_截图",
            ),
            "制冷与空调设备运行操作作业": (
                "制冷证_到期日期",
                "制冷证_应复审日期",
                "制冷证_实际复审日期",
                "制冷证_截图",
            ),
            "高处安装、维护、拆除作业": (
                "登高证_到期日期",
                "登高证_应复审日期",
                "登高证_实际复审日期",
                "登高证_截图",
            ),
        }

        # 遍历查询结果
        for cert_data in person.查询结果:
            操作项目 = cert_data.get("操作项目", "")
            有效期结束日期 = cert_data.get("有效期结束日期", "")

            # 查找对应的证书类型
            target_fields = None
            if 操作项目 in cert_mapping:
                target_fields = cert_mapping[操作项目]
            elif "制冷与空调" in 操作项目:
                # 模糊匹配制冷证
                target_fields = cert_mapping["制冷与空调设备运行操作作业"]

            if target_fields:
                (
                    到期日期字段,
                    应复审日期字段,
                    实际复审日期字段,
                    截图字段,
                ) = target_fields

                到期日期目标字段 = self._resolve_available_field(到期日期字段)
                应复审目标字段 = self._resolve_available_field(应复审日期字段)
                实际复审目标字段 = self._resolve_available_field(实际复审日期字段)
                截图目标字段 = self._resolve_available_field(截图字段.replace("_截图", ""))

                # 设置基本日期 (仅当对应字段在飞书中存在时)
                if 到期日期目标字段:
                    setattr(person, 到期日期字段, 有效期结束日期)
                if 应复审目标字段:
                    setattr(person, 应复审日期字段, cert_data.get("应复审日期", ""))
                if 实际复审目标字段:
                    setattr(person, 实际复审日期字段, cert_data.get("实际复审日期", ""))

                if 截图目标字段:
                    setattr(person, 截图字段, cert_data.get("screenshot", ""))

    def get_results(self) -> List[Person]:
        """获取所有人员信息（包含查询结果）"""
        return self.people

    def export_to_json(self, filename: str = "查询结果.json"):
        """导出结果到JSON文件"""
        if self.result_dir and not os.path.isabs(filename):
            filename = os.path.join(self.result_dir, filename)

        data = [p.to_dict() for p in self.people]
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        self.log(f"结果已导出到: {filename}")
        return filename

    def print_summary(self):
        """打印查询结果摘要"""
        self.log("\n========== 查询结果摘要 ==========")

        success_count = sum(1 for p in self.people if p.查询状态 == "success")
        fail_id_count = sum(1 for p in self.people if p.查询状态 == "fail_id")
        fail_no_data = sum(1 for p in self.people if p.查询状态 == "fail_no_data")
        fail_other = sum(1 for p in self.people if p.查询状态 == "fail_other")
        skipped_count = sum(1 for p in self.people if p.查询状态 == "skipped")
        not_queried = sum(1 for p in self.people if not p.查询状态)

        self.log(f"总人数: {len(self.people)}")
        self.log(f"  ✅ 查询成功: {success_count}")
        self.log(f"  ⚠️ 身份证错误: {fail_id_count}")
        self.log(f"  ⚠️ 无证书信息: {fail_no_data}")
        self.log(f"  ❌ 其他失败: {fail_other}")
        self.log(f"  ⏭️ 无需查询: {skipped_count}")
        self.log(f"  ⏳ 未查询: {not_queried}")

    def update_feishu(self):
        """
        将查询结果更新到飞书多维表格

        更新字段：
        - 高压证-到期日期, 高压证-应复审日期, 高压证-实际复审日期, 高压证
        - 低压证-到期日期, 低压证-应复审日期, 低压证-实际复审日期, 低压证
        - 制冷证-到期日期, 制冷证-应复审日期, 制冷证-实际复审日期, 制冷证
        - 登高证-到期日期, 登高证-应复审日期, 登高证-实际复审日期, 登高证
        """
        self.log("\n========== 第三步：更新飞书表格 ==========")

        def date_to_timestamp(date_str: str) -> int:
            """将日期字符串转换为时间戳（毫秒）"""
            if not date_str:
                return None
            try:
                from datetime import datetime

                dt = datetime.strptime(date_str, "%Y-%m-%d")
                return int(dt.timestamp() * 1000)
            except:
                return None

        # 截图根目录
        if self.screenshots_dir and os.path.exists(self.screenshots_dir):
            screenshots_dir = self.screenshots_dir
        else:
            screenshots_dir = str(OUTPUTS_ROOT / "screenshots")

        self.log(f"使用截图目录: {screenshots_dir}")

        updates = []
        for person in self.people:
            # 只更新查询成功的记录
            if person.查询状态 == "success" and person.source_id:
                # 构建要更新的字段（飞书字段名使用 - 分隔）
                fields = {}

                # 辅助函数：处理并上传截图
                def process_screenshot(filename):
                    if not filename:
                        return None
                    path = os.path.join(screenshots_dir, filename)
                    if not os.path.exists(path):
                        self.log(f"Attachment file not found, skipped: {filename}")
                        self.log("Text/date fields will continue updating; task will not stop")
                        return None
                
                    token = self.feishu_reader.upload_attachment(path)
                    if token:
                        return [{"file_token": token}]
                
                    self.log(f"Attachment upload failed (skipped): {filename}")
                    self.log("Text/date fields will continue updating; task will not stop")
                    return None
                
                field_configs = [
                    ("高压证-到期日期", person.高压证_到期日期, "date"),
                    ("高压证-应复审日期", person.高压证_应复审日期, "date"),
                    ("高压证-实际复审日期", person.高压证_实际复审日期, "date"),
                    ("高压证", person.高压证_截图, "attachment"),
                    ("低压证-到期日期", person.低压证_到期日期, "date"),
                    ("低压证-应复审日期", person.低压证_应复审日期, "date"),
                    ("低压证-实际复审日期", person.低压证_实际复审日期, "date"),
                    ("低压证", person.低压证_截图, "attachment"),
                    ("制冷证-到期日期", person.制冷证_到期日期, "date"),
                    ("制冷证-应复审日期", person.制冷证_应复审日期, "date"),
                    ("制冷证-实际复审日期", person.制冷证_实际复审日期, "date"),
                    ("制冷证", person.制冷证_截图, "attachment"),
                    ("登高证-到期日期", person.登高证_到期日期, "date"),
                    ("登高证-应复审日期", person.登高证_应复审日期, "date"),
                    ("登高证-实际复审日期", person.登高证_实际复审日期, "date"),
                    ("登高证", person.登高证_截图, "attachment"),
                ]

                for logical_field_name, val, field_type in field_configs:
                    actual_field_name = self._resolve_available_field(logical_field_name)
                    if actual_field_name and val:
                        if field_type == "date":
                            ts = date_to_timestamp(val)
                            if ts:
                                fields[actual_field_name] = ts
                        elif field_type == "attachment":
                            attach = process_screenshot(val)
                            if attach:
                                fields[actual_field_name] = attach
                        else:
                            fields[actual_field_name] = val

                if fields:
                    updates.append({"record_id": person.source_id, "fields": fields})
                    self.log(
                        f"  准备更新: {person.姓名} (含附件: {sum(1 for k in fields if k in ['高压证', '低压证', '制冷证', '登高证'])}个)"
                    )

        if updates:
            self.log(f"\n共 {len(updates)} 条记录待更新...")

            # 分批更新，每批10条
            batch_size = 10
            total_success = 0
            total_failed = 0

            for i in range(0, len(updates), batch_size):
                batch = updates[i : i + batch_size]
                self.log(f"  正在更新第 {i // batch_size + 1} 批（{len(batch)}条）...")
                result = self.feishu_reader.batch_update_records(batch)
                total_success += result.get("success", 0)
                total_failed += result.get("failed", 0)

                # 清理当前批次内存
                del batch

            # 清理updates列表释放内存
            del updates

            self.log(f"\n飞书更新完成: 成功 {total_success}, 失败 {total_failed}")
            return {"success": total_success, "failed": total_failed}
        else:
            self.log("没有需要更新的记录")
            return {"success": 0, "failed": 0}


def run_certificate_query(
    app_id: str,
    app_secret: str,
    app_token: str,
    table_id: str,
    query_all: bool = True,
    query_count: int = None,
    auto_update_feishu: bool = True,
    concurrent_workers: int = 3,
    progress_callback: Callable[[List[Person]], None] = None,
    user_data_dir: str = None,
    screenshots_dir: str = None,
    result_dir: str = None,
    logger: Callable[[str], None] = None,
) -> Dict[str, Any]:
    """
    证书查询接口函数

    封装了整个查询流程：从飞书读取 -> 查询证书 -> 更新飞书表格

    Args:
        app_id: 飞书应用ID
        app_secret: 飞书应用密钥
        app_token: 多维表格Token
        table_id: 表格ID
        query_all: 是否查询全部（默认True）。如果query_count有值则此参数不生效
        query_count: 查询人数（可选，指定后query_all不生效）
        auto_update_feishu: 是否自动更新飞书表格（默认True）
        user_data_dir: Chrome缓存目录（可选，用于隔离）
        screenshots_dir: 截图保存目录（可选，用于隔离）
        logger: 日志回调函数
    Returns:
        dict: {
            "total": 总人数,
            "queried": 已查询人数,
            "success": 查询成功人数,
            "failed": 查询失败人数,
            "feishu_updated": 飞书更新结果,
            "people": Person对象列表
        }
    """
    if logger:
        logger(f"\n{'=' * 50}")
        logger("证书查询系统启动")
        logger(f"{'=' * 50}")
    else:
        print(f"\n{'=' * 50}")
        print("证书查询系统启动")
        print(f"{'=' * 50}")

    # 初始化系统
    system = IntegratedCertificateSystem(
        app_id=app_id,
        app_secret=app_secret,
        app_token=app_token,
        table_id=table_id,
        concurrent_workers=concurrent_workers,
        user_data_dir=user_data_dir,
        screenshots_dir=screenshots_dir,
        result_dir=result_dir,
        logger=logger,
    )

    # 1. 从飞书加载人员信息
    people = system.load_from_feishu()
    if progress_callback:
        progress_callback(people)

    if not people:
        load_error = getattr(system.feishu_reader, "last_error", "")
        if load_error:
            raise RuntimeError(load_error)
        return {
            "total": 0,
            "queried": 0,
            "success": 0,
            "failed": 0,
            "feishu_updated": {"success": 0, "failed": 0},
            "people": [],
        }

    # 2. 确定查询数量
    # query_all=True 时必须查询全部，即使上层误传了旧的 query_count。
    if query_all:
        max_count = None  # None表示全部
    elif query_count is not None and query_count > 0:
        max_count = query_count
    else:
        max_count = 5  # 默认查询5条

    system.log(
        f"查询范围: 全部 {len(people)} 人"
        if max_count is None
        else f"查询范围: 前 {max_count} 人 / 共 {len(people)} 人"
    )

    # 3. 执行查询
    system.query_certificates(max_count=max_count, progress_callback=progress_callback)

    # 4. 统计结果
    success_count = sum(1 for p in people if p.查询状态 == "success")
    skipped_count = sum(1 for p in people if p.查询状态 == "skipped")
    fail_count = sum(
        1 for p in people if p.查询状态 and p.查询状态 not in ("success", "skipped")
    )
    queried_count = sum(1 for p in people if p.查询状态)

    # 5. 打印摘要
    system.print_summary()

    # 6. 导出结果
    system.export_to_json()

    # 7. 更新飞书表格
    feishu_result = {"success": 0, "failed": 0}
    if auto_update_feishu and success_count > 0:
        feishu_result = system.update_feishu()

    result = {
        "total": len(people),
        "queried": queried_count,
        "success": success_count,
        "failed": fail_count,
        "skipped": skipped_count,
        "feishu_updated": feishu_result,
        "excel_file": getattr(system, "last_excel_file", None),  # 导出文件路径
        "people": people,
    }

    print(f"\n{'=' * 50}")
    print("查询完成")
    print(f"{'=' * 50}")

    return result


def _person_snapshot_key(person: Person) -> str:
    """Return a stable key for detecting new/changed Feishu rows."""
    return person.source_id or person.身份证号 or f"{person.姓名}|{person.员工工号}"


def _person_snapshot_payload(person: Person) -> Dict[str, Any]:
    """Only include source fields that should trigger an incremental re-query."""
    return {
        "姓名": person.姓名,
        "身份证号": person.身份证号,
        "员工工号": person.员工工号,
        "岗位": person.岗位,
        "公司名称": person.公司名称,
        "用工性质": person.用工性质,
        "上岗证件要求": person.上岗证件要求,
    }


def _build_people_snapshot(people: List[Person]) -> Dict[str, Any]:
    records = {}
    for person in people:
        key = _person_snapshot_key(person)
        if not key:
            continue
        payload = _person_snapshot_payload(person)
        records[key] = {
            "fingerprint": json.dumps(payload, ensure_ascii=False, sort_keys=True),
            "record_id": person.source_id,
            "name": person.姓名,
            "id_number": person.身份证号,
            "employee_no": person.员工工号,
        }
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "records": records,
    }


def _load_people_snapshot(snapshot_file: str) -> Dict[str, Any]:
    if not snapshot_file or not os.path.exists(snapshot_file):
        return {"records": {}}
    try:
        with open(snapshot_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"records": {}}
    except Exception:
        return {"records": {}}


def _save_people_snapshot(snapshot_file: str, snapshot: Dict[str, Any]):
    if not snapshot_file:
        return
    snapshot_dir = os.path.dirname(snapshot_file)
    if snapshot_dir:
        os.makedirs(snapshot_dir, exist_ok=True)
    with open(snapshot_file, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)


def refresh_feishu_snapshot(
    app_id: str,
    app_secret: str,
    app_token: str,
    table_id: str,
    snapshot_file: str,
    logger: Callable[[str], None] = None,
) -> Dict[str, Any]:
    """Refresh the local Feishu personnel snapshot after a full sync."""

    def log(msg: str):
        if logger:
            logger(msg)
        else:
            print(msg)

    system = IntegratedCertificateSystem(
        app_id=app_id,
        app_secret=app_secret,
        app_token=app_token,
        table_id=table_id,
        logger=logger,
    )
    people = system.load_from_feishu()
    if not people:
        load_error = getattr(system.feishu_reader, "last_error", "")
        if load_error:
            raise RuntimeError(load_error)

    snapshot = _build_people_snapshot(people)
    _save_people_snapshot(snapshot_file, snapshot)
    log(f"飞书人员快照已刷新: {len(snapshot.get('records', {}))} 条")
    return {
        "total": len(people),
        "snapshot_file": snapshot_file,
        "snapshot_records": len(snapshot.get("records", {})),
    }


def run_incremental_certificate_query(
    app_id: str,
    app_secret: str,
    app_token: str,
    table_id: str,
    snapshot_file: str,
    auto_update_feishu: bool = True,
    concurrent_workers: int = 3,
    progress_callback: Callable[[List[Person]], None] = None,
    user_data_dir: str = None,
    screenshots_dir: str = None,
    result_dir: str = None,
    logger: Callable[[str], None] = None,
    query_on_first_snapshot: bool = False,
) -> Dict[str, Any]:
    """Query only new or changed Feishu personnel and sync results back."""

    if logger:
        logger("\n" + "=" * 50)
        logger("飞书新增/更新人员检查启动")
        logger("=" * 50)
    else:
        print(f"\n{'=' * 50}")
        print("飞书新增/更新人员检查启动")
        print(f"{'=' * 50}")

    system = IntegratedCertificateSystem(
        app_id=app_id,
        app_secret=app_secret,
        app_token=app_token,
        table_id=table_id,
        concurrent_workers=concurrent_workers,
        user_data_dir=user_data_dir,
        screenshots_dir=screenshots_dir,
        result_dir=result_dir,
        logger=logger,
    )

    people = system.load_from_feishu()
    if progress_callback:
        progress_callback(people)

    if not people:
        load_error = getattr(system.feishu_reader, "last_error", "")
        if load_error:
            raise RuntimeError(load_error)
        return {
            "total": 0,
            "changed": 0,
            "queried": 0,
            "success": 0,
            "failed": 0,
            "feishu_updated": {"success": 0, "failed": 0},
            "people": [],
        }

    old_snapshot = _load_people_snapshot(snapshot_file)
    old_records = old_snapshot.get("records", {}) if isinstance(old_snapshot, dict) else {}
    new_snapshot = _build_people_snapshot(people)
    new_records = new_snapshot.get("records", {})

    if not old_records and not query_on_first_snapshot:
        _save_people_snapshot(snapshot_file, new_snapshot)
        system.log(f"首次建立飞书人员快照: {len(new_records)} 条，本次不触发查询")
        return {
            "total": len(people),
            "changed": 0,
            "queried": 0,
            "success": 0,
            "failed": 0,
            "feishu_updated": {"success": 0, "failed": 0},
            "snapshot_initialized": True,
            "snapshot_file": snapshot_file,
            "people": people,
        }

    changed_keys = []
    new_count = 0
    updated_count = 0
    for key, record in new_records.items():
        old_record = old_records.get(key)
        if not old_record:
            changed_keys.append(key)
            new_count += 1
        elif old_record.get("fingerprint") != record.get("fingerprint"):
            changed_keys.append(key)
            updated_count += 1

    removed_count = len([key for key in old_records if key not in new_records])
    changed_key_set = set(changed_keys)
    changed_people = [person for person in people if _person_snapshot_key(person) in changed_key_set]

    system.log(
        f"飞书人员变化: 新增 {new_count}，更新 {updated_count}，删除 {removed_count}，待查询 {len(changed_people)}"
    )

    if not changed_people:
        _save_people_snapshot(snapshot_file, new_snapshot)
        return {
            "total": len(people),
            "changed": 0,
            "queried": 0,
            "success": 0,
            "failed": 0,
            "feishu_updated": {"success": 0, "failed": 0},
            "new": new_count,
            "updated": updated_count,
            "removed": removed_count,
            "snapshot_file": snapshot_file,
            "people": people,
        }

    system.people = changed_people
    if progress_callback:
        progress_callback(system.people)

    system.query_certificates(max_count=None, progress_callback=progress_callback)

    success_count = sum(1 for p in changed_people if p.查询状态 == "success")
    skipped_count = sum(1 for p in changed_people if p.查询状态 == "skipped")
    fail_count = sum(
        1
        for p in changed_people
        if p.查询状态 and p.查询状态 not in ("success", "skipped")
    )
    queried_count = sum(1 for p in changed_people if p.查询状态)

    system.print_summary()
    system.export_to_json("新增更新人员查询结果.json")

    feishu_result = {"success": 0, "failed": 0}
    if auto_update_feishu and success_count > 0:
        feishu_result = system.update_feishu()

    _save_people_snapshot(snapshot_file, new_snapshot)
    system.log(f"飞书人员快照已更新: {len(new_records)} 条")

    return {
        "total": len(people),
        "changed": len(changed_people),
        "queried": queried_count,
        "success": success_count,
        "failed": fail_count,
        "skipped": skipped_count,
        "new": new_count,
        "updated": updated_count,
        "removed": removed_count,
        "feishu_updated": feishu_result,
        "snapshot_file": snapshot_file,
        "people": changed_people,
    }


def main():
    """主函数（交互式）"""
    system = IntegratedCertificateSystem()

    # 1. 从飞书加载人员信息
    people = system.load_from_feishu()

    # 打印前3个人信息预览
    print("\n--- 人员信息预览（前3条）---")
    for p in people[:3]:
        print(f"  {p.姓名} | {p.身份证号} | {p.岗位}")

    # 2. 询问是否开始查询
    print(f"\n共 {len(people)} 人待查询")
    print("是否开始查询证书？")
    print("  1. 查询全部")
    print("  2. 查询前2条（测试）")
    print("  3. 取消")

    choice = input("请选择 (1/2/3): ").strip()

    if choice == "1":
        system.query_certificates()
    elif choice == "2":
        system.query_certificates(max_count=2)
    else:
        print("已取消查询")
        return

    # 3. 打印摘要
    system.print_summary()

    # 4. 导出结果
    system.export_to_json()

    # 5. 询问是否更新飞书表格
    success_count = sum(1 for p in people if p.查询状态 == "success")
    if success_count > 0:
        print(f"\n有 {success_count} 条记录可更新到飞书表格")
        print("是否更新飞书表格？")
        print("  1. 是，更新")
        print("  2. 否，跳过")

        update_choice = input("请选择 (1/2): ").strip()
        if update_choice == "1":
            system.update_feishu()
        else:
            print("已跳过飞书更新")

    # 6. 打印一个完整的Person对象示例
    print("\n--- Person对象示例（第一条已查询的记录）---")
    for p in people:
        if p.查询状态:
            print(p.to_json())
            break


if __name__ == "__main__":
    main()
