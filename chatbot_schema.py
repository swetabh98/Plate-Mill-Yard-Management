"""YAI-only source mappings. No global Yard Management classification changes."""
COLUMN_MAP = {
    'V_THICKNESS': ['BATCH-V_THICKNESS'], 'V_WIDTH': ['BATCH-V_WIDTH'],
    'V_LENGTH': ['BATCH-V_LENGTH'], 'V_PIECES': ['BATCH-V_PIECES'],
    'V_INT_GRADE': ['BATCH-V_INT_GRADE'],
    'V_EXT_GRADE': ['BATCH-P_EXT_GRADE'], 'EXT_GRADE': ['BATCH-P_EXT_GRADE'],
    'QUALITYREMARK': ['BATCH-V_QUALITYREMARK'],
    'CustomerName': ['Ship to party Name'],
    'CustomerCity': ['Ship to party City'],
    'Shiping Destination': ['Ship to party City'],
    'SBU_RelStatus': ['SBU_Rel_text'],
    'DispMode': ['Disp Mode'], 'PaymentStatus': ['Payment Status'],
    'Status': ['Status'], 'Batch Storage Bin': ['Batch Storage Bin'],
}
STOCK_BAYS = ('EF', 'AC', 'CD', 'DE', 'CTL', 'BWP')
TABLE_COLUMNS = ['Batch','SO_ITEM','CustomerName','BinNo','Status','Material_Status','Qty','Aging Days','V_THICKNESS','V_WIDTH','V_LENGTH']
