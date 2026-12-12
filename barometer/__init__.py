"""大A晴雨表（宝妈·小白·散户社区情绪指数）原生集成包。

源码移植自 china-retail-barometer（MIT，Copyright (c) 2026 Contributors），
Tristan 2026-12-12 确认移植。采集+打分在 fund 后台每交易日 16:30 跑，
读数存 fund 现有 SQLite，一个数据库一个端口。
"""
