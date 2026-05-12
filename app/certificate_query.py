import time
import random
import base64
import os
import sys
import shutil
import uuid
from pathlib import Path
import pandas as pd
from datetime import datetime
from io import BytesIO
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from PIL import Image

try:
    import ddddocr

    HAS_DDDDOCR = True
except ImportError as e:
    print(f"警告: 无法加载 ddddocr (可能是因为缺少 ONNX Runtime 或 VC++ 运行库): {e}")
    HAS_DDDDOCR = False


class CertificateQuery:
    """高低压证书查询自动化类"""

    @staticmethod
    def _runtime_root() -> Path:
        if getattr(sys, "frozen", False):
            return Path(sys.executable).resolve().parent
        return Path(__file__).resolve().parent.parent

    @staticmethod
    def _runtime_roots():
        """运行时资源查找路径：优先 exe 同级，其次 PyInstaller onefile 解压目录。"""
        roots = [CertificateQuery._runtime_root()]
        if getattr(sys, "frozen", False):
            bundle_root = Path(getattr(sys, "_MEIPASS", roots[0]))
            roots.append(bundle_root)

        unique_roots = []
        seen = set()
        for root in roots:
            key = str(root)
            if key not in seen:
                seen.add(key)
                unique_roots.append(root)
        return unique_roots

    @staticmethod
    def _outputs_root() -> Path:
        runtime_root = CertificateQuery._runtime_root()
        return runtime_root if runtime_root.name.lower() == "outputs" else runtime_root / "outputs"

    @staticmethod
    def _kill_chrome_processes(cache_dir_identifier):
        """强制关闭指定缓存目录的Chrome进程

        Args:
            cache_dir_identifier: 用于匹配进程的标识符，应该是完整路径或唯一标识
        """
        import subprocess

        try:
            # 使用更精确的匹配：完整路径标识符
            # 将路径中的反斜杠转换为双反斜杠以用于 WMIC 查询
            escaped_path = cache_dir_identifier.replace("\\", "\\\\")

            # 查找使用该缓存目录的Chrome进程
            cmd = f"wmic process where \"commandline like '%{escaped_path}%'\" get processid 2>nul"
            result = subprocess.run(
                cmd, shell=True, capture_output=True, text=True, timeout=5
            )

            pids = [p.strip() for p in result.stdout.split() if p.strip().isdigit()]

            if pids:
                for pid in pids:
                    subprocess.run(
                        ["taskkill", "/F", "/PID", pid], capture_output=True, timeout=3
                    )
                time.sleep(0.5)  # 缩短等待时间
        except Exception as e:
            print(f"尝试清理进程失败: {e}")

    def __init__(self, user_data_dir=None, screenshots_dir=None, logger=None):
        """初始化浏览器"""
        import atexit
        import sys

        # 保存 logger
        self.logger = logger

        def log(msg):
            if self.logger:
                try:
                    self.logger(msg)
                except:
                    print(msg)
            else:
                print(msg)

        log("正在初始化Chrome浏览器...")
        options = webdriver.ChromeOptions()

        runtime_root = self._runtime_root()
        runtime_roots = self._runtime_roots()

        # 使用传入的 user_data_dir 或默认路径
        if user_data_dir:
            self.cache_dir = user_data_dir
        else:
            self.cache_dir = str(runtime_root / "chrome_cache")

        os.makedirs(self.cache_dir, exist_ok=True)
        log(f"使用缓存目录: {self.cache_dir}")
        sys.stdout.flush()  # Ensure log is seen

        options.add_argument(f"--user-data-dir={self.cache_dir}")

        # 禁用自动化检测
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_experimental_option(
            "excludeSwitches", ["enable-automation", "enable-logging"]
        )
        options.add_experimental_option("useAutomationExtension", False)

        # 优化无头模式和防崩溃配置
        options.add_argument("--headless=new")
        options.add_argument("--disable-gpu")
        options.add_argument("--window-size=1920,1080")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        # 移除固定端口避免多任务冲突，让Chrome自动分配
        # options.add_argument("--remote-debugging-port=9222")
        options.add_argument("--remote-allow-origins=*")  # Fix connection issues
        options.add_argument("--ignore-certificate-errors")
        options.add_argument("--log-level=3")

        def first_existing(paths):
            for path in paths:
                if path and os.path.exists(path):
                    return path
            return None

        # Browser/driver paths:
        # 1) bundled runtime path next to EXE
        # 2) bundled runtime path inside PyInstaller onefile extraction dir
        # 3) EXE directory (for manually dropped driver)
        # 4) common system install path
        bundled_chrome_paths = []
        bundled_driver_paths = []
        for root in runtime_roots:
            bundled_chrome_paths.extend(
                [
                    str(root / "runtime" / "chrome" / "chrome.exe"),
                    str(root / "chrome.exe"),
                ]
            )
            bundled_driver_paths.extend(
                [
                    str(root / "runtime" / "chromedriver.exe"),
                    str(root / "chromedriver.exe"),
                ]
            )

        chrome_exe = first_existing(
            bundled_chrome_paths
            + [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                os.path.join(
                    os.environ.get("LOCALAPPDATA", ""),
                    "Google",
                    "Chrome",
                    "Application",
                    "chrome.exe",
                ),
            ]
        )
        driver_exe = first_existing(
            bundled_driver_paths
        )

        if chrome_exe:
            log(f"Using Chrome binary: {chrome_exe}")
            options.binary_location = chrome_exe
        else:
            log(
                "Chrome binary not found in bundled path; using Selenium Manager system detection."
            )

        # Selenium 4.10+ service management
        from selenium.webdriver.chrome.service import Service

        if driver_exe:
            log(f"Using explicit chromedriver: {driver_exe}")
            service = Service(executable_path=driver_exe)
        else:
            log("No local chromedriver found; Selenium Manager will auto-resolve.")
            service = Service()

        # Try Chrome first
        try:
            self.driver = webdriver.Chrome(service=service, options=options)
        except Exception as e:
            log(f"Chrome startup failed: {e}")
            log("Trying cleanup and one more Chrome attempt...")

            cache_dir_name = os.path.basename(self.cache_dir)
            self._kill_chrome_processes(cache_dir_name)

            if os.path.exists(self.cache_dir):
                try:
                    shutil.rmtree(self.cache_dir, ignore_errors=True)
                    log("Chrome cache cleanup completed")
                    os.makedirs(self.cache_dir, exist_ok=True)
                except Exception as e2:
                    log(f"Cache cleanup failed (may still be in use): {e2}")

            try:
                self.driver = webdriver.Chrome(service=service, options=options)
            except Exception as e3:
                log(f"Second Chrome startup failed: {e3}")
                log("Trying Edge fallback...")

                edge_options = webdriver.EdgeOptions()
                edge_options.add_argument(f"--user-data-dir={self.cache_dir}")
                edge_options.add_argument("--headless=new")
                edge_options.add_argument("--disable-gpu")
                edge_options.add_argument("--window-size=1920,1080")
                edge_options.add_argument("--no-sandbox")
                edge_options.add_argument("--disable-dev-shm-usage")
                edge_options.add_argument("--ignore-certificate-errors")
                edge_options.add_argument("--log-level=3")

                edge_exe = first_existing(
                    [
                        *[
                            str(root / "runtime" / "edge" / "msedge.exe")
                            for root in runtime_roots
                        ],
                        *[str(root / "msedge.exe") for root in runtime_roots],
                        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                        os.path.join(
                            os.environ.get("LOCALAPPDATA", ""),
                            "Microsoft",
                            "Edge",
                            "Application",
                            "msedge.exe",
                        ),
                    ]
                )
                if edge_exe:
                    log(f"Using Edge binary: {edge_exe}")
                    edge_options.binary_location = edge_exe

                from selenium.webdriver.edge.service import Service as EdgeService

                edge_driver = first_existing(
                    [
                        *[
                            str(root / "runtime" / "msedgedriver.exe")
                            for root in runtime_roots
                        ],
                        *[str(root / "msedgedriver.exe") for root in runtime_roots],
                    ]
                )
                if edge_driver:
                    log(f"Using explicit msedgedriver: {edge_driver}")
                    edge_service = EdgeService(executable_path=edge_driver)
                else:
                    log("No local msedgedriver found; Selenium Manager will auto-resolve.")
                    edge_service = EdgeService()

                try:
                    self.driver = webdriver.Edge(service=edge_service, options=edge_options)
                    log("Edge fallback startup succeeded.")
                except Exception as edge_err:
                    log(f"Edge fallback also failed: {edge_err}")
                    log(
                        "Please install Chrome or Edge, or place chromedriver/msedgedriver next to the EXE."
                    )
                    raise e3

        self.wait = WebDriverWait(self.driver, 15)

        if HAS_DDDDOCR:
            try:
                self.ocr = ddddocr.DdddOcr(show_ad=False)
            except Exception as e:
                log(f"ddddocr 实例初始化失败: {e}")
                self.ocr = None
        else:
            self.ocr = None
            log("\n" + "!" * 50)
            log(" [提示] 验证码自动识别模块暂不可用")
            log(" [原因] 运行环境可能缺少：VC_redist.x64.exe (VC++ 运行库)")
            log(" [解决] 请运行根目录下的 VC_redist.x64.exe 安装后重试即可")
            log("!" * 50 + "\n")

        # 使用传入的 screenshots_dir 或默认路径
        if screenshots_dir:
            self.screenshots_dir = screenshots_dir
        else:
            self.screenshots_dir = str(self._outputs_root() / "screenshots")

        os.makedirs(self.screenshots_dir, exist_ok=True)
        log(f"表格截图将保存至: {self.screenshots_dir}")

        # 记录Chrome进程ID
        try:
            self.chrome_pid = self.driver.service.process.pid
        except:
            self.chrome_pid = None

        # 注册程序退出时的清理函数
        atexit.register(self.close)
        log("浏览器初始化完成")
        self._closed = False

    def log(self, msg: str):
        """日志输出辅助函数"""
        if self.logger:
            try:
                self.logger(msg)
            except:
                print(msg)
        else:
            print(msg)

        # 同时也刷新stdout确保控制台可见
        if not self.logger:
            import sys

            sys.stdout.flush()

    def close(self):
        """关闭浏览器（确保无论如何都关闭）"""
        if self._closed:
            return
        self._closed = True

        # 1. 优先使用taskkill强制杀死Chrome进程（使用完整路径匹配）
        try:
            self._kill_chrome_processes(self.cache_dir)
        except Exception as e:
            print(f"进程清理失败: {e}")

        # 2. 尝试正常关闭
        try:
            if hasattr(self, "driver"):
                self.driver.quit()
        except:
            pass

    def open_website(self):
        """打开目标网站"""
        url = "https://cx.mem.gov.cn/special"
        self.log(f"正在打开网站: {url}")
        self.driver.get(url)
        # 等待查询按钮出现即可开始操作，不需要等待页面完全加载
        try:
            self.wait.until(
                EC.presence_of_element_located(
                    (By.XPATH, "//button[contains(@class, 'queryBtn')]")
                )
            )
            self.log("网站打开成功，查询按钮已就绪")
        except Exception as e:
            self.log(f"等待查询按钮超时，继续尝试: {e}")
            time.sleep(2)

    def select_id_card_type(self, max_retry=3):
        """选择证件类型为身份证，带重试逻辑"""
        # print("正在选择证件类型...")

        for attempt in range(1, max_retry + 1):
            try:
                # 点击证件类型下拉框
                dropdown = self.wait.until(
                    EC.element_to_be_clickable(
                        (
                            By.XPATH,
                            "//input[@placeholder='请选择证件类型' and @readonly]",
                        )
                    )
                )
                dropdown.click()
                time.sleep(1)

                # 选择"身份证"选项
                id_card_option = self.wait.until(
                    EC.element_to_be_clickable(
                        (
                            By.XPATH,
                            "//li[@class='el-select-dropdown__item']//span[text()='身份证']",
                        )
                    )
                )
                id_card_option.click()
                time.sleep(0.5)

                # 验证选择是否成功：检查输入框的值
                dropdown_value = dropdown.get_attribute("value") or ""
                if "身份证" in dropdown_value:
                    print("证件类型选择完成：身份证")
                    return True
                else:
                    print(f"第 {attempt} 次选择未成功，当前值: {dropdown_value}")
                    if attempt < max_retry:
                        time.sleep(1)
                        continue

            except Exception as e:
                print(f"第 {attempt} 次选择证件类型失败: {e}")
                if attempt < max_retry:
                    time.sleep(1)
                    # 尝试刷新页面恢复
                    try:
                        self.driver.refresh()
                        time.sleep(2)
                    except:
                        pass
                    continue
                else:
                    raise Exception(f"选择证件类型失败，已重试{max_retry}次")

        raise Exception(f"选择证件类型失败，已重试{max_retry}次")

    def input_id_number(self, id_number="130126200010285555"):
        """输入证件号码"""
        print("正在输入证件号码 ")
        try:
            id_input = self.wait.until(
                EC.presence_of_element_located(
                    (
                        By.XPATH,
                        "//input[@placeholder='请输入证件号码' and @maxlength='18']",
                    )
                )
            )
            id_input.clear()
            id_input.send_keys(id_number)
            print("证件号码输入完成")
            time.sleep(0.5)
        except Exception as e:
            print(f"输入证件号码失败: {e}")
            raise

    def input_name(self, name="李世龙"):
        """输入姓名"""
        # print(f"正在输入姓名: {name}")
        try:
            name_input = self.wait.until(
                EC.presence_of_element_located(
                    (By.XPATH, "//input[@placeholder='请输入姓名']")
                )
            )
            name_input.clear()
            name_input.send_keys(name)
            print("姓名输入完成")
            time.sleep(0.5)
        except Exception as e:
            print(f"输入姓名失败: {e}")
            raise

    def recognize_and_input_captcha(self):
        """识别并输入验证码"""
        # print("正在识别验证码...")
        if self.ocr is None:
            print(
                "警告: 验证码识别模块不可用，无法自动通过验证码。请先安装 VC++ 运行库。"
            )
            return None

        try:
            # 定位验证码图片
            captcha_img = self.wait.until(
                EC.presence_of_element_located(
                    (By.XPATH, "//img[@class='yzm-style-img']")
                )
            )

            # 尝试直接截图获取验证码（更通用，支持Base64和HTTP链接）
            try:
                # 确保元素在视口内
                self.driver.execute_script(
                    "arguments[0].scrollIntoView();", captcha_img
                )
                time.sleep(0.5)  # 等待渲染

                print("尝试截图验证码...")
                img_data = captcha_img.screenshot_as_png

                if img_data:
                    print(f"截图成功，数据大小: {len(img_data)} bytes")
                    # 使用OCR识别
                    print("开始OCR识别...")
                    captcha_text = self.ocr.classification(img_data)
                    print(f"OCR识别结果: {captcha_text}")

                    # 输入验证码
                    captcha_input = self.driver.find_element(
                        By.XPATH, "//input[@placeholder='请输入验证码']"
                    )
                    captcha_input.clear()
                    captcha_input.send_keys(captcha_text)
                    time.sleep(0.5)
                    return captcha_text
                else:
                    print("截图数据为空")
            except Exception as e:
                print(f"验证码截图/OCR失败: {e}")
                import traceback

                traceback.print_exc()

            # 如果截图失败，尝试传统的Base64提取（保留作为备选）
            img_src = captcha_img.get_attribute("src")
            print(f"尝试读取src属性: {str(img_src)[:50]}...")  # 打印前50个字符 debug

            if img_src and img_src.startswith("data:image"):
                # ... existing base64 logic if needed ...
                pass

            return None

        except Exception as e:
            print(f"识别验证码失败: {e}")
            raise

    def click_query_button(self):
        """点击查询按钮"""
        # print("正在点击查询按钮...")
        try:
            query_btn = self.wait.until(
                EC.element_to_be_clickable(
                    (
                        By.XPATH,
                        "//button[@class='el-button queryBtn el-button--primary el-button--small']",
                    )
                )
            )
            query_btn.click()
            # print("查询按钮点击成功")
            time.sleep(3)  # 等待页面加载
        except Exception as e:
            print(f"点击查询按钮失败: {e}")
            raise

    def extract_table_data(self, id_number=None, name=None):
        """提取表格数据（支持多个表格）"""
        print("正在提取表格数据...")
        try:
            # 等待页面加载
            time.sleep(2)

            # 查找所有的表格
            tables = self.driver.find_elements(
                By.XPATH,
                "//table[@class='el-descriptions__table is-bordered el-descriptions--medium']",
            )

            if not tables:
                print("未找到任何表格")
                return []

            # 1. 动态增加页面底部高度，确保最后一个表格能被完整滚动到舒适位置
            try:
                self.driver.execute_script(
                    """
                    var spacer = document.getElementById('screenshot-spacer');
                    if (!spacer) {
                        spacer = document.createElement('div');
                        spacer.id = 'screenshot-spacer';
                        spacer.style.height = '500px';
                        document.body.appendChild(spacer);
                    }
                """
                )
            except:
                pass

            print(f"找到 {len(tables)} 个表格")
            all_tables_data = []

            for table_index, table in enumerate(tables, 1):
                # 检查该表格前面是否有"历史数据"分隔符
                try:
                    is_after_history = self.driver.execute_script(
                        """
                        var table = arguments[0];
                        var dividers = document.querySelectorAll('.el-divider__text');
                        for (var i = 0; i < dividers.length; i++) {
                            if (dividers[i].textContent.includes('历史数据')) {
                                var position = table.compareDocumentPosition(dividers[i]);
                                if (position & 2) return true;
                            }
                        }
                        return false;
                    """,
                        table,
                    )

                    if is_after_history:
                        print(f"  跳过历史记录表格 (第 {table_index} 个)")
                        continue
                except:
                    pass

                data = {}
                rows = table.find_elements(
                    By.XPATH, ".//tr[@class='el-descriptions-row']"
                )

                for row in rows:
                    labels = row.find_elements(By.TAG_NAME, "th")
                    contents = row.find_elements(By.TAG_NAME, "td")
                    for i in range(0, len(labels)):
                        if i < len(contents):
                            label = labels[i].text.strip()
                            content = contents[i].text.strip()
                            if label:
                                data[label] = content

                if data:
                    # 数据一致性校验：防止读取到上一人的残留数据
                    extracted_name = data.get("姓名", "").strip()
                    if name and extracted_name and extracted_name != name.strip():
                        print(
                            f"  ⚠ 警告: 表格姓名 ({extracted_name}) 与查询姓名 ({name}) 不匹配，跳过残留数据"
                        )
                        continue

                    existing_index = -1
                    core_fields = ["操作项目", "有效期结束日期", "姓名", "初领日期"]
                    for i, prev_data in enumerate(all_tables_data):
                        if all(data.get(f) == prev_data.get(f) for f in core_fields):
                            existing_index = i
                            break

                    should_process = False
                    replace_index = -1

                    if existing_index == -1:
                        should_process = True
                    else:
                        new_has_review = bool(data.get("实际复审日期", "").strip())
                        old_has_review = bool(
                            all_tables_data[existing_index]
                            .get("实际复审日期", "")
                            .strip()
                        )
                        if new_has_review and not old_has_review:
                            should_process = True
                            replace_index = existing_index
                            print(
                                f"  发现更完整的记录 (含实际复审日期)，将替换原有记录"
                            )

                    if should_process:
                        # 截图逻辑优化：滚动 + 延时 + 重试
                        try:
                            # 增加随机后缀以确保文件名在同一秒内多次请求时唯一
                            rand_suffix = uuid.uuid4().hex[:6]
                            timestamp = datetime.now().strftime("%H%M%S")
                            safe_name = "".join(
                                x
                                for x in (name or "unknown")
                                if x.isalnum() or x in "._- "
                            )
                            safe_id = "".join(
                                x
                                for x in (id_number or "unknown")
                                if x.isalnum() or x in "._- "
                            )
                            op_item = data.get("操作项目", "unknown")
                            safe_op = "".join(
                                x for x in op_item if x.isalnum() or x in "._- "
                            )

                            filename = f"{safe_name}_{safe_id}_{safe_op}_{timestamp}_{rand_suffix}.png"
                            filepath = os.path.join(self.screenshots_dir, filename)

                            # 如果是替换旧记录，先尝试清理旧的截图文件
                            if replace_index != -1:
                                old_img_name = all_tables_data[replace_index].get(
                                    "screenshot"
                                )
                                if old_img_name:
                                    old_img_path = os.path.join(
                                        self.screenshots_dir, old_img_name
                                    )
                                    try:
                                        if os.path.exists(old_img_path):
                                            os.remove(old_img_path)
                                    except Exception as ee:
                                        self.log(f"  清理旧截图失败 (可忽略): {ee}")

                            # 使用更稳定的滚动方式
                            self.driver.execute_script(
                                "arguments[0].scrollIntoView({block: 'center', behavior: 'instant'});",
                                table,
                            )
                            time.sleep(0.8)  # 给一点点渲染时间

                            # 截图重试逻辑
                            for attempt in range(2):
                                try:
                                    table.screenshot(filepath)
                                    if (
                                        os.path.exists(filepath)
                                        and os.path.getsize(filepath) > 1000
                                    ):
                                        data["screenshot"] = filename
                                        self.log(f"  表格截图已保存: {filename}")
                                        break
                                except Exception as e:
                                    if attempt == 0:
                                        self.log(
                                            f"  第 {attempt + 1} 次截图失败，尝试重试..."
                                        )
                                        time.sleep(1)
                                    else:
                                        raise e
                        except Exception as se:
                            self.log(f"  ⚠ 表格基础截图彻底失败: {se}")
                            data["screenshot"] = None

                        if replace_index != -1:
                            all_tables_data[replace_index] = data
                        else:
                            all_tables_data.append(data)

            return all_tables_data

        except Exception as e:
            self.log(f"提取表格数据失败: {e}")
            import traceback

            traceback.print_exc()
            return []

    def click_back_button(self):
        """点击返回按钮并确保页面正确"""
        self.log("正在点击返回按钮...")
        target_url = "https://cx.mem.gov.cn/special"
        try:
            # 尝试定位包含"返回"文本的元素
            back_btn = self.wait.until(
                EC.element_to_be_clickable(
                    (By.XPATH, "//span[contains(text(), '返回')]")
                )
            )
            back_btn.click()
            self.log("返回按钮点击成功")
            time.sleep(2)  # 等待页面重置

        except Exception as e:
            self.log(f"点击返回按钮失败: {e}")
            # 如果点击span失败，尝试找外层的按钮或其他可能的结构
            try:
                back_btn = self.driver.find_element(
                    By.XPATH, "//div[contains(text(), '返回')]"
                )
                back_btn.click()
                self.log("尝试点击div返回成功")
                time.sleep(2)
            except:
                pass

        # 检查当前网址是否正确，如果不正确则重新访问
        current_url = self.driver.current_url
        if target_url not in current_url:
            self.log(f"⚠ 网址不正确 ({current_url})，重新访问目标页面...")
            self.driver.get(target_url)

        # 无论如何都等待证件类型下拉框出现，确保页面就绪
        try:
            self.wait.until(
                EC.presence_of_element_located(
                    (By.XPATH, "//input[@placeholder='请选择证件类型']")
                )
            )
            self.log("页面已就绪")
        except:
            self.log("等待页面元素超时，尝试刷新...")
            self.driver.refresh()
            time.sleep(2)

    def check_id_input_error(self):
        """检查身份证输入是否有错误提示"""
        try:
            # 查找所有错误提示元素
            error_elements = self.driver.find_elements(
                By.CLASS_NAME, "el-form-item__error"
            )
            for elem in error_elements:
                if elem.is_displayed():
                    text = elem.text.strip()
                    # 检测多种身份证错误提示
                    if (
                        "身份证件号码校验位错误" in text
                        or "请输入15位或18位身份证件号码" in text
                        or "身份证件号码格式错误" in text
                    ):
                        self.log(f"⚠ 检测到身份证错误: {text}")
                        return text
            return None
        except Exception:
            return None

    def check_no_result(self):
        """检查是否显示'没有查询到相关证件信息'"""
        try:
            # 查找无结果提示
            no_cert_elements = self.driver.find_elements(
                By.CLASS_NAME, "nocert-content"
            )
            for elem in no_cert_elements:
                if elem.is_displayed() and "没有查询到相关证件信息" in elem.text:
                    self.log("⚠ 检测到无相关证件信息")
                    return True
            return False
        except Exception:
            return False

    def save_batch_to_excel(self, success_data, failed_data, filename=None):
        """保存批量数据到Excel文件（包含成功和失败两个Sheet）"""
        self.log("\n正在保存批量数据到Excel...")
        try:
            if not success_data and not failed_data:
                self.log("没有数据可保存")
                return None

            if not filename:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                filename = f"证书查询汇总_{timestamp}.xlsx"

            # 统一保存到 outputs/ 目录下
            output_dir = str(self._outputs_root())
            os.makedirs(output_dir, exist_ok=True)

            # 如果 filename 只是个名字，就拼上路径；如果已经是全路径，则保持不变
            if not os.path.isabs(filename) and os.sep not in filename:
                full_path = os.path.join(output_dir, filename)
            else:
                full_path = filename

            # 使用ExcelWriter保存多个Sheet
            with pd.ExcelWriter(full_path, engine="openpyxl") as writer:
                # 1. 保存成功数据
                if success_data:
                    df_success = pd.DataFrame(success_data)
                    # 数据去重
                    if (
                        "姓名" in df_success.columns
                        and "操作项目" in df_success.columns
                    ):
                        original_count = len(df_success)
                        df_success.drop_duplicates(
                            subset=["姓名", "操作项目"], keep="first", inplace=True
                        )
                        new_count = len(df_success)
                        if original_count != new_count:
                            self.log(
                                f"  成功记录去重: {original_count} -> {new_count} 行"
                            )

                    df_success.to_excel(writer, sheet_name="查询成功结果", index=False)
                    self.log(f"  成功记录已保存: {len(df_success)} 条")

                # 2. 保存失败数据
                if failed_data:
                    df_failed = pd.DataFrame(failed_data)
                    df_failed.to_excel(writer, sheet_name="查询失败记录", index=False)
                    self.log(f"  失败记录已保存: {len(df_failed)} 条")

            self.log(f"当前所有数据已保存到文件: {filename}")
            return filename

        except Exception as e:
            self.log(f"保存Excel失败: {e}")
            import traceback

            traceback.print_exc()
            return None

    def refresh_captcha(self):
        """刷新验证码"""
        self.log("正在刷新验证码...")
        try:
            captcha_img = self.driver.find_element(
                By.XPATH, "//img[@class='yzm-style-img']"
            )
            captcha_img.click()
            time.sleep(1)  # 等待图片加载
            self.log("验证码已刷新")
        except Exception as e:
            self.log(f"刷新验证码失败: {e}")

    def handle_alert(self):
        """处理可能出现的弹窗"""
        try:
            # 等短一点时间检查弹窗，避免长时间阻塞
            WebDriverWait(self.driver, 2).until(EC.alert_is_present())
            alert = self.driver.switch_to.alert
            self.log(f"检测到弹窗提示: {alert.text}")
            alert.accept()
            self.log("弹窗已关闭")
            return True
        except:
            return False

    def process_person(self, id_number, name, max_retries=5, skip_select_type=False):
        """
        处理单个人的查询
        Returns:
            tuple: (status, data)
            status: 'success', 'fail_id', 'fail_no_data', 'fail_other'
            data: 成功时为list，失败时为dict
        """
        self.log(f"\n>>> 开始查询: {name} ")

        try:
            # 如果不跳过，则选择证件类型
            if not skip_select_type:
                self.select_id_card_type()

            self.input_id_number(id_number)
            self.input_name(name)

            # 输入完姓名后检查身份证错误提示
            time.sleep(0.5)
            id_error = self.check_id_input_error()
            if id_error:
                return "fail_id", {
                    "姓名": name,
                    "证件号码": id_number,
                    "失败原因": id_error,
                    "查询时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }

            # 完整的查询重试循环
            for attempt in range(max_retries):
                self.log(f"--- 第 {attempt + 1} 次尝试查询 ---")

                # 刷新验证码逻辑
                if attempt > 0:
                    self.refresh_captcha()

                # 识别并输入验证码
                captcha_code = None
                for _ in range(3):
                    try:
                        code = self.recognize_and_input_captcha()
                        if code and len(code) >= 4:
                            captcha_code = code
                            break
                        else:
                            self.log("本地识别结果异常，自动刷新重试...")
                            self.refresh_captcha()
                    except Exception as e:
                        self.log(f"识别过程出错: {e}")

                if not captcha_code:
                    self.log("验证码多次识别失败，跳过本次查询尝试")
                    continue

                # 点击查询
                self.click_query_button()

                # 2. 检查结果
                # A. 检查是否有弹窗
                if self.handle_alert():
                    self.log("查询被弹窗打断（可能是验证码错误），准备重试...")
                    continue

                # B. 检查是否有"无相关信息"提示
                # 注意：这个提示是查询成功后的结果，不需要重试，直接算作失败记录
                if self.check_no_result():
                    return "fail_no_data", {
                        "姓名": name,
                        "证件号码": id_number,
                        "失败原因": "没有查询到相关证件信息",
                        "查询时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    }

                # C. 尝试提取表格数据
                try:
                    tables = self.extract_table_data(id_number=id_number, name=name)
                    if tables:
                        return "success", tables
                    else:
                        # 未找到表格直接记录为失败，不再重试
                        self.log("未找到任何表格，记录为查询失败")
                        return "fail_no_data", {
                            "姓名": name,
                            "证件号码": id_number,
                            "失败原因": "未找到任何表格数据",
                            "查询时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        }

                except Exception as e:
                    self.log(f"提取数据时出错: {e}")

            self.log(f"❌ {name} 达到最大重试次数 ({max_retries}次)，查询失败")
            return "fail_other", {
                "姓名": name,
                "证件号码": id_number,
                "失败原因": "多次尝试后查询超时或验证码错误",
                "查询时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }

        except Exception as e:
            # 任何未预期的异常都返回失败状态
            print(f"❌ {name} 查询过程发生异常: {e}")
            return "fail_other", {
                "姓名": name,
                "证件号码": id_number,
                "失败原因": f"查询过程异常: {str(e)}",
                "查询时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }

    def run_batch(self, people_list):
        """批量运行查询"""
        print(f"开始批量查询，共 {len(people_list)} 人")

        self.open_website()

        all_success_results = []
        all_failed_results = []

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"证书查询汇总_{timestamp}.xlsx"
        skip_next_select = False  # 是否跳过下一个人的证件类型选择
        try:
            for idx, person in enumerate(people_list):
                name = person.get("name")
                id_number = person.get("id_number")

                # 执行查询（根据上一次状态决定是否跳过选择证件类型）
                status, result_data = self.process_person(
                    id_number, name, skip_select_type=skip_next_select
                )
                skip_next_select = False  # 默认下一次不跳过

                if status == "success":
                    print(f"✓ {name} 查询成功，获取 {len(result_data)} 条记录")
                    all_success_results.extend(result_data)
                    # 成功后需要点击返回
                    self.click_back_button()

                elif status == "fail_no_data":
                    print(f"⚠ {name} 查询结果: 无相关信息")
                    all_failed_results.append(result_data)
                    # 查无显示也是结果页，需要点击返回
                    self.click_back_button()

                elif status == "fail_id":
                    print(f"⚠ {name} 身份证格式错误: {result_data['失败原因']}")
                    all_failed_results.append(result_data)
                    # 身份证错误后不刷新，下一个人跳过选择证件类型
                    skip_next_select = True
                else:  # fail_other
                    print(f"❌ {name} 查询失败: {result_data['失败原因']}")
                    all_failed_results.append(result_data)
                    # 其他错误状态不明，刷新一下最稳妥
                    print("尝试刷新页面以恢复状态...")
                    self.driver.refresh()
                    time.sleep(2)

                # 每次处理完都保存一次
                self.save_batch_to_excel(
                    all_success_results, all_failed_results, filename
                )

                time.sleep(1)  # 间隔一下

        except KeyboardInterrupt:
            print("\n用户中断程序")
        except Exception as e:
            print(f"\n程序执行出错: {e}")
            import traceback

            traceback.print_exc()
        finally:
            print("\n批量查询结束")
            print("浏览器将保持打开状态，按Ctrl+C退出...")
            while True:
                time.sleep(1)

    def run_batch_with_results(
        self,
        people_list,
        per_person_callback=None,
        excel_filename=None,
        result_file_path=None,
        delay_range=None,
        save_excel_every: int = 1,
        enable_excel: bool = True,
    ):
        """
        批量运行查询并返回结果（用于被其他模块调用）

        Args:
            people_list: [{'id_number': 'xxx', 'name': 'xxx'}, ...]
            per_person_callback: 回调函数，每查完一个人调用一次
            excel_filename: 输出 Excel 文件名（或全路径）
            result_file_path: 输出 JSONL 文件名（或全路径）

        Returns:
            tuple: (result_file_path, excel_filename)
        """
        print(f"开始批量查询，共 {len(people_list)} 人")

        self.open_website()

        # 使用临时文件存储结果，避免大量数据占用内存
        import json

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        # Make sure directory exists, use runtime_root/outputs for consistency
        result_dir = str(self._outputs_root())
        os.makedirs(result_dir, exist_ok=True)
        if result_file_path:
            result_file = result_file_path
        else:
            result_file = os.path.join(result_dir, f"查询结果_{timestamp}.jsonl")

        all_success_results = [] if enable_excel else None  # 仅用于Excel保存
        all_failed_results = [] if enable_excel else None

        if not excel_filename:
            excel_filename = f"证书查询汇总_{timestamp}.xlsx"
        skip_next_select = False
        query_count = 0

        if save_excel_every is None or save_excel_every < 1:
            save_excel_every = 1

        try:
            for idx, person in enumerate(people_list):
                name = person.get("name")
                id_number = person.get("id_number")

                # 在循环内捕获单条查询的异常，确保不影响后续查询
                try:
                    # 执行查询
                    status, result_data = self.process_person(
                        id_number, name, skip_select_type=skip_next_select
                    )
                    skip_next_select = False

                    # 构建结果记录
                    query_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    result_record = {
                        "id_number": id_number,
                        "name": name,
                        "status": status,
                        "data": result_data if status == "success" else [],
                        "error": ""
                        if status == "success"
                        else (
                            result_data.get("失败原因", "")
                            if isinstance(result_data, dict)
                            else ""
                        ),
                        "query_time": query_time,
                    }

                    # 流式写入临时文件（每查询一人就追加写入）
                    with open(result_file, "a", encoding="utf-8") as f:
                        f.write(json.dumps(result_record, ensure_ascii=False) + "\n")

                    # 每查完一个人触发回调
                    if per_person_callback:
                        try:
                            per_person_callback(result_record)
                        except Exception as cb_e:
                            print(f"Progress callback error: {cb_e}")

                    query_count += 1

                    # 存储结果用于Excel保存
                    if status == "success":
                        print(f"✓ {name} 查询成功，获取 {len(result_data)} 条记录")
                        if all_success_results is not None:
                            all_success_results.extend(result_data)
                        self.click_back_button()

                    elif status == "fail_no_data":
                        print(f"⚠ {name} 查询结果: 无相关信息")
                        if all_failed_results is not None:
                            all_failed_results.append(result_data)
                        self.click_back_button()

                    elif status == "fail_id":
                        print(f"⚠ {name} 身份证格式错误: {result_data['失败原因']}")
                        if all_failed_results is not None:
                            all_failed_results.append(result_data)
                        skip_next_select = True

                    else:  # fail_other
                        print(f"❌ {name} 查询失败: {result_data['失败原因']}")
                        if all_failed_results is not None:
                            all_failed_results.append(result_data)
                        print("尝试刷新页面以恢复状态...")
                        try:
                            self.driver.refresh()
                            time.sleep(2)
                        except:
                            pass

                except Exception as e:
                    # 单条查询异常，记录失败并继续下一条
                    print(f"❌ {name} 查询过程发生异常: {e}")
                    failed_record = {
                        "姓名": name,
                        "证件号码": id_number,
                        "失败原因": f"查询异常: {str(e)}",
                        "查询时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    if all_failed_results is not None:
                        all_failed_results.append(failed_record)

                    # 写入临时文件
                    query_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    result_record = {
                        "id_number": id_number,
                        "name": name,
                        "status": "fail_other",
                        "data": [],
                        "error": f"查询异常: {str(e)}",
                        "query_time": query_time,
                    }
                    with open(result_file, "a", encoding="utf-8") as f:
                        f.write(json.dumps(result_record, ensure_ascii=False) + "\n")

                    if per_person_callback:
                        try:
                            per_person_callback(result_record)
                        except Exception as cb_e:
                            print(f"Progress callback error: {cb_e}")

                    query_count += 1

                    # 尝试刷新页面恢复
                    try:
                        self.driver.refresh()
                        time.sleep(2)
                    except:
                        pass

                # 按频率保存 Excel（默认每次都保存）
                if enable_excel and save_excel_every > 0:
                    if (
                        query_count % save_excel_every == 0
                        or idx == len(people_list) - 1
                    ):
                        try:
                            self.save_batch_to_excel(
                                all_success_results or [],
                                all_failed_results or [],
                                excel_filename,
                            )
                        except:
                            pass

                if delay_range and len(delay_range) == 2:
                    try:
                        time.sleep(random.uniform(delay_range[0], delay_range[1]))
                    except Exception:
                        time.sleep(1)
                else:
                    time.sleep(1)

        except KeyboardInterrupt:
            print("\n用户中断程序")
        except Exception as e:
            print(f"\n程序执行出错（循环外）: {e}")
            import traceback

            traceback.print_exc()
        finally:
            print(f"\n批量查询结束，共处理 {query_count} 人")
            print(f"结果文件: {result_file}")
            # 关闭浏览器
            self.close()

        return result_file, excel_filename

    def run_batch_memory(self, people_list, delay_range=None):
        """
        批量运行查询并直接返回数据结果列表 (不保存文件)

        Args:
            people_list: [{'id_number': 'xxx', 'name': 'xxx'}, ...]

        Returns:
            list: 所有查询成功的表格数据列表
        """
        self.open_website()

        all_results = []
        skip_next_select = False

        try:
            for person in people_list:
                name = person.get("name")
                id_number = person.get("id_number")

                try:
                    status, result_data = self.process_person(
                        id_number, name, skip_select_type=skip_next_select
                    )
                    skip_next_select = False

                    if status == "success":
                        # result_data 是一个 list，每个元素是一个 dict (表格的一行)
                        all_results.extend(result_data)
                        self.click_back_button()
                    elif status == "fail_no_data":
                        self.click_back_button()
                    elif status == "fail_id":
                        skip_next_select = True
                    else:
                        try:
                            self.driver.refresh()
                            time.sleep(2)
                        except:
                            pass
                except Exception as e:
                    print(f"Error processing {name}: {e}")
                    try:
                        self.driver.refresh()
                        time.sleep(2)
                    except:
                        pass

                if delay_range and len(delay_range) == 2:
                    try:
                        time.sleep(random.uniform(delay_range[0], delay_range[1]))
                    except Exception:
                        time.sleep(0.5)
                else:
                    time.sleep(0.5)

        finally:
            self.close()

        return all_results


if __name__ == "__main__":
    # 人员列表
    people = [
        # 1. 正常存在的记录 (验证成功流程)
        {"id_number": "13012620001028361X", "name": "李世龙"},
        # 2. 格式错误的ID (验证ID错误检测)
        {"id_number": "123456", "name": "测试错误ID"},
        # 3. 不存在的记录 (验证无结果检测)
        {"id_number": "13012620001028361X", "name": "测试无结果"},
    ]

    # 创建查询实例并运行
    query = CertificateQuery()
    query.run_batch(people)
