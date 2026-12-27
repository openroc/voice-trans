"""vt 命令行入口: python -m vt [gui|doctor|run|file|devices|cli-args]

gui      打开图形界面(默认)
doctor   预检(加 --start-llama 才会尝试拉起 llama-server)
run      按配置跑实时链路
file     按配置跑文件模式: python -m vt file <wav> [--out out.wav]
devices  列出音频设备
cli-args 把配置转成 pipeline.py 的命令行参数, 以 JSON 数组输出(给 vt-cli.ps1 用)
"""
import argparse
import json
import os
import sys

from . import config as cfgmod

ROOT = cfgmod.ROOT


def _ensure_path():
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)


def cmd_gui(args, cfg):
    from . import gui
    # 把 --config 传下去: 不传的话界面会回落到仓库里的 config.toml,
    # 跟命令行给的路径对不上(静默用错配置)
    gui.main(config_path=args.config)


def cmd_doctor(args, cfg):
    from . import doctor as doc
    from . import llamactl
    if args.start_llama:
        ok, detail = llamactl.start_llama(cfg)
        print(("OK   " if ok else "ERR  ") + detail)
    checks = doc.run_checks(cfg)
    print(doc.format_checks(checks))
    level = doc.worst_level(checks)
    print()
    print("结论: " + {"ok": "都正常", "warn": "有警告(见上)", "error": "有错误, 先解决再启动"}[level])
    return 1 if level == "error" else 0


def cmd_run(args, cfg):
    _ensure_path()
    import pipeline
    ns = cfgmod.build_args(cfg)
    extra = list(getattr(args, "extra", []) or [])
    if extra:
        # 命令行上多给的参数原样透给 pipeline.py 的解析器。
        # argparse 的规矩: 命名空间里已经有的值不会被默认值盖掉,
        # 只有命令行显式给了的才会覆盖 —— 所以配置里的值不会丢。
        try:
            ns = pipeline.build_parser().parse_args(extra, namespace=ns)
        except SystemExit:
            raise
        except Exception as e:
            print(f"参数解析失败: {e}")
            return 2
    # 日志落盘: 和 pipeline.main() 做同一件事(这条路径不经过 pipeline.main(),
    # 不然 run.log_file 在这里就是配而不用的)
    log_fh = pipeline.open_log_file(getattr(ns, "log_file", None))
    try:
        pipeline.run_live(ns)
    finally:
        if log_fh is not None:
            log_fh.close()
    return 0


def cmd_file(args, cfg):
    _ensure_path()
    import pipeline
    ns = cfgmod.build_args(cfg, {"file": args.wav, "out": args.out})
    log_fh = pipeline.open_log_file(getattr(ns, "log_file", None))
    try:
        pipeline.run_file(ns)
    finally:
        if log_fh is not None:
            log_fh.close()
    return 0


def cmd_devices(args, cfg):
    _ensure_path()
    import pipeline
    import sounddevice as sd
    for i, d in enumerate(sd.query_devices()):
        print(f"{i:3d}  in={d['max_input_channels']} out={d['max_output_channels']}  {d['name']}")
    return 0


def cmd_cli_args(args, cfg):
    """把配置转成 pipeline.py 的命令行参数, 以 JSON 数组输出。

    vt-cli.ps1 用它拿到"当前配置对应的参数", 再在后面追加命令行上临时给的
    参数(argparse 后给的值覆盖先给的), 最后直接起 pipeline.py。
    输出里不含脚本名(argv[1:]), 调用方自己知道要跑哪个文件。
    """
    ns = cfgmod.build_args(cfg)
    argv = cfgmod.args_to_cli(ns)
    print(json.dumps(argv[1:], ensure_ascii=False))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="vt", description="中文语音->英文语音 小工具")
    ap.add_argument("--config", default=cfgmod.CONFIG_PATH, help="配置文件路径")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("gui", help="打开图形界面")
    p_doctor = sub.add_parser("doctor", help="预检")
    p_doctor.add_argument("--start-llama", action="store_true",
                          help="预检时顺便拉起 llama-server")
    sub.add_parser("run", help="按配置跑实时链路"
                                 "(后面的参数原样透给 pipeline.py, 如 --barge-in)")
    p_file = sub.add_parser("file", help="按配置跑文件模式")
    p_file.add_argument("wav")
    p_file.add_argument("--out", default="out.wav")
    sub.add_parser("devices", help="列出音频设备")
    sub.add_parser("cli-args", help="输出配置对应的 pipeline.py 参数(JSON)")
    # parse_known_args: 子命令后面多给的参数不报错, 留给 pipeline.py 的解析器
    args, extra = ap.parse_known_args(argv)
    args.extra = extra

    os.chdir(ROOT)
    cfg, note = cfgmod.load_config(args.config)
    if note:
        print(f"提示: {note}")

    cmd = args.cmd or "gui"
    fn = {"gui": cmd_gui, "doctor": cmd_doctor, "run": cmd_run,
          "file": cmd_file, "devices": cmd_devices,
          "cli-args": cmd_cli_args}[cmd]
    return fn(args, cfg) or 0


def _fail(exc):
    """pythonw 启动时没有控制台, 异常会完全静默 -> 落盘 + 弹窗."""
    import traceback
    log = os.path.join(ROOT, "tools", "vt_error.log")
    try:
        with open(log, "a", encoding="utf-8") as f:
            f.write(traceback.format_exc() + "\n")
    except OSError:
        pass
    try:
        import tkinter.messagebox as mb
        mb.showerror("vt 启动失败", f"{exc}\n\n详情见 {log}")
    except Exception:
        pass


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as _e:  # noqa: BLE001 - 顶层兜底, 别让 GUI 静默死掉
        _fail(_e)
        sys.exit(1)
