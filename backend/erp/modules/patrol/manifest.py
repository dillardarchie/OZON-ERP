from ..contracts import ModuleDefinition
from .router import router

module = ModuleDefinition(
    key="patrol",
    label="巡查跟卖",
    description="同步在线商品，巡查其他卖家报价，管理跟卖保护清单与证明文件。",
    router=router,
)
