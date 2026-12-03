"""分拣线推理网关（FastAPI）。

模块划分：
- config.py   环境变量 / 运行时可调配置
- models.py   两个按特征分类、耗时可调的本地模型样例（粗筛 / 精检）
- engine.py   送检记录、粗筛任务、唯一精检执行位、优先级队列、时限看门狗
- schemas.py  /docs 使用的请求体模型
- main.py     FastAPI 路由与生命周期
- dashboard.py 根路径的轻量可视化面板（可选，/docs 仍是主提交入口）
"""

__version__ = "1.0.0"
