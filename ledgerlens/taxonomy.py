"""Small, stable personal-finance taxonomy shared by the UI and ledger adapter.

The goal is not accountant-grade double-entry bookkeeping.  It is a personal
cash-flow ledger with three clear buckets: consumption, income, and balance
sheet moves (transfers, deposits, receivables).  A short fixed category list
keeps monthly comparisons meaningful.
"""
EXPENSE_CATEGORIES = ('餐饮', '交通', '居住', '购物', '上贡', '人情', '工作垫付', '其他')
INCOME_CATEGORIES = ('工资', '其他收入')

LEGACY = {
    '餐饮美食': '餐饮', '交通出行': '交通', '日用百货': '购物',
    '商业服务': '其他', '住房物业': '居住', '通讯': '居住',
    '娱乐': '购物', '其他支出': '其他', '转账红包': '其他',
    '餐饮': '餐饮', '交通': '交通', '购物': '购物', '居住': '居住',
    '上贡': '上贡', '人情': '人情', '工作垫付': '工作垫付', '其他': '其他',
    '工资': '工资', '其他收入': '其他收入',
}


def is_income_kind(kind):
    return kind == 'income'


def normalize(kind, category):
    """Map legacy/free-text category names to the fixed list."""
    category = (category or '').strip()
    if is_income_kind(kind):
        return category if category in INCOME_CATEGORIES else (
            '工资' if category == '工资' else '其他收入')
    if category in EXPENSE_CATEGORIES:
        return category
    return LEGACY.get(category, '其他')


def suggest(record):
    """Conservative suggestion from source fields; never a final decision."""
    text = (record.get('counterparty', '') + ' ' + record.get('description', '') + ' '
            + record.get('type', ''))
    if record.get('platform') == 'alipay':
        mapped = {'餐饮美食': '餐饮', '交通出行': '交通', '日用百货': '购物',
                  '商业服务': '其他'}.get(record.get('type'))
        if mapped:
            return mapped
    if any(k in text for k in ('麦田', '房租', '合租', '租赁', '物业', '宽带', '水费', '电费', '家电维修', '维修')):
        return '居住'
    if any(k in text for k in ('滴滴', '高德', '轨道', '交通', '铁路', '航空', '货拉拉', '骑安', '顺风车', '充电')):
        return '交通'
    if any(k in text for k in ('上贡', '亲属卡', '🐰')):
        return '上贡'
    if any(k in text for k in ('花艺', '生日', '红包', '礼品', '礼物')):
        return '人情'
    if any(k in text for k in ('健身', '团购')):
        return '其他'
    food = ('餐', '饭', '面', '粉', '饺', '肉', '烧烤', '咖啡', '奶茶', '凉皮', '私房菜',
            '小碗菜', '牛肉面', '拌粉', '炸鸡', '汉堡', '糕点', '餐厅', '米线', '麻辣烫',
            '火锅', '烤肉', '串', '小吃', '早餐', '包子', '粥', '饼', '麦当劳', '肯德基',
            '必胜客', '优合', '梦中情', '煎饼', '早阳', '全日', '三姐')
    if any(k in text for k in food):
        return '餐饮'
    if any(k in text for k in ('点餐', '收银', '外卖')) and not any(
            k in text for k in ('便利店', '超市', '维修', '健身', '团购')):
        return '餐饮'
    if any(k in text for k in ('便利店', '超市', '盒马', '京东', '拼多多', '淘宝', '天猫',
                               '抖音', '美团', '商城', 'Apple', '腾讯', 'iCloud', '会员', '视频')):
        return '购物'
    return '其他'
