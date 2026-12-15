
"""Docker 内的固定指标计算入口。"""
import json
import runpy
import sys


def main() -> None:
    """从 stdin 读取标准化输入，并在 stdout 返回唯一计算结果。"""
    inputs = json.load(sys.stdin)
    value = runpy.run_path("/metric.py")["compute_metric"](inputs)
    print(json.dumps({"status": "SUCCESS", "value": value}, allow_nan=False))


if __name__ == "__main__":
    main()
