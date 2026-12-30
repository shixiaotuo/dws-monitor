"""兼容短命令 python3 fix_dn.py [dn_... ...]。默认核对全部 DN。"""
import argparse
import sys
sys.dont_write_bytecode = True
import monitor

if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',default='config.json')
    parser.add_argument('--output')
    parser.add_argument('nodes',nargs='*')
    a=parser.parse_args()
    sys.argv=[sys.argv[0],'fix','--config',a.config]
    if a.output:
        sys.argv.extend(['--output',a.output])
    if a.nodes:
        sys.argv.extend(['--only']+a.nodes)
    try:
        sys.exit(monitor.main())
    except (ValueError,OSError,TypeError) as exc:
        sys.exit('运行失败 '+str(exc))
