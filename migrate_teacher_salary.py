"""Migration: thêm Lịch đi làm giáo viên + Quản lý lương.

Tạo các bảng mới trong attendance.db (không đụng vào dữ liệu đang có):
  - teacher_work_schedule   : lịch đi làm cố định của giáo viên (thứ + ca)
  - teacher_salary_config   : lương cứng / lương chuyên cần cố định
  - teacher_monthly_salary  : bảng lương từng tháng
  - holiday_date            : ngày nghỉ chung của trung tâm

Chạy: python migrate_teacher_salary.py
An toàn khi chạy lại nhiều lần (idempotent). Tự backup DB trước khi tạo bảng.
"""
import os
import shutil
from datetime import datetime

from sqlalchemy import inspect

from app import app, db
from models import TeacherWorkSchedule, TeacherSalaryConfig, TeacherMonthlySalary, HolidayDate

NEW_MODELS = [TeacherWorkSchedule, TeacherSalaryConfig, TeacherMonthlySalary, HolidayDate]


def backup_db():
    src = os.path.join(app.instance_path, 'attendance.db')
    if not os.path.exists(src):
        return None
    dst = f"{src}.bak_salary_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    shutil.copy2(src, dst)
    print(f'- Đã backup DB: {dst}')
    return dst


def migrate():
    engine = db.engines['attendance']
    existing = set(inspect(engine).get_table_names())

    missing = [m for m in NEW_MODELS if m.__tablename__ not in existing]
    if not missing:
        print('- Tất cả bảng đã tồn tại, không cần làm gì.')
        return

    backup_db()
    for model in missing:
        model.__table__.create(bind=engine, checkfirst=True)
        print(f'- Đã tạo bảng {model.__tablename__}.')


def main():
    with app.app_context():
        migrate()
        print('Migration hoàn tất.')


if __name__ == '__main__':
    main()
