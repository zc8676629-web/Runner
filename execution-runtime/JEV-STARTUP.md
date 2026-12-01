# Jev 启动

固定步骤直接由 Runner 执行。计划允许语义候选判断时，队列在开始前检查模型依赖和本机凭据。配置和检查都不请求模型，运行时由获准步骤触发。

```sh
python3 runner.py credentials --help
python3 runner.py configure --help
python3 runner.py models --check-only
```

凭据文件保存于本机私有目录。使用自己的模型和密钥。直接启动执行队列时，`execution-runtime/launch_queue.py --help` 提供解释器、模型源码和凭据文件路径参数。
