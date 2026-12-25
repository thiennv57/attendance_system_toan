import re
import os
import unicodedata
from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify, send_file, abort, send_from_directory, make_response
from flask_login import LoginManager, login_user, login_required, logout_user, current_user
import sqlite3
from apscheduler.schedulers.background import BackgroundScheduler
from backup_manager import backup_databases, get_backup_files, restore_backup
import atexit

def get_db_connection():
    conn = sqlite3.connect('instance/attendance.db')
    conn.row_factory = sqlite3.Row
    return conn
from functools import wraps
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import or_, cast, String, Integer, func
from sqlalchemy.orm import aliased
from datetime import datetime, date, timedelta
import pandas as pd
import calendar
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, time
from sqlalchemy import or_, and_, func # Add 'and_' for combined filters
import io
import csv
from urllib.parse import urlsplit

from models import (db, User, Student, Schedule, Attendance, Tuition, TeacherStudentAssignment,
                    TestExam, TestScore, TeacherAttendance, TeacherWorkSchedule,
                    TeacherSalaryConfig, TeacherMonthlySalary, HolidayDate)
from utils import import_excel_data, get_students_for_slot, remove_diacritics

TIME_SLOT_1 = 'Ca 1: 18h -19h30'
TIME_SLOT_2 = 'Ca 2: 19h30 - 21h'
TIME_SLOT_SAT_AFTERNOON = 'Ca chiều: 14h30 - 16h'
DOUBLE_SLOT_VALUE = '__double_slot__'

# Schedule.day_of_week: 2 = Thứ Hai ... 7 = Thứ Bảy
SATURDAY_DAY_OF_WEEK = 7
ISO_DAY_TO_SCHEDULE_DAY = {1: 2, 2: 3, 3: 4, 4: 5, 5: 6, 6: 7, 7: None}

# Thứ tự ca theo giờ bắt đầu trong ngày
ALL_TIME_SLOTS = [TIME_SLOT_SAT_AFTERNOON, TIME_SLOT_1, TIME_SLOT_2]
# Ca chỉ mở cho một số ngày nhất định trong tuần
DAY_ONLY_TIME_SLOTS = {TIME_SLOT_SAT_AFTERNOON: {SATURDAY_DAY_OF_WEEK}}


def get_time_slots_for_day(day_of_week):
    """Danh sách ca học mở cho một ngày trong tuần (2..7)."""
    slots = []
    for slot in ALL_TIME_SLOTS:
        allowed_days = DAY_ONLY_TIME_SLOTS.get(slot)
        if allowed_days is None or day_of_week in allowed_days:
            slots.append(slot)
    return slots


def get_time_slots_for_date(target_date):
    """Danh sách ca học mở cho một ngày cụ thể."""
    if target_date is None:
        return get_time_slots_for_day(None)
    return get_time_slots_for_day(ISO_DAY_TO_SCHEDULE_DAY.get(target_date.isoweekday()))


def build_slot_options():
    """Tất cả ca học kèm ngày áp dụng, dùng dựng dropdown chọn ca.

    day_only = số thứ trong tuần (2..7) nếu ca chỉ mở đúng một ngày, ngược lại None.
    Template dùng giá trị này để ẩn/hiện option theo ngày đang chọn.
    """
    options = []
    for slot in ALL_TIME_SLOTS:
        allowed_days = DAY_ONLY_TIME_SLOTS.get(slot)
        day_only = sorted(allowed_days)[0] if allowed_days and len(allowed_days) == 1 else None
        options.append({'value': slot, 'label': slot, 'day_only': day_only})
    return options
ATTENDANCE_COMMENT_SUPPORTED = hasattr(Attendance, 'comment')
DEFAULT_TEST_ATTEMPT_COUNT = 10
TEST_SCORE_PATTERN = re.compile(r'^(?:10(?:\.0+)?|[0-9](?:\.\d+)?)$')
TEST_ATTEMPT_LABELS = {
    1: 'Lần 1',
    2: 'Lần 2',
    3: 'Lần 3'
}


def fold_search_text(text):
    """Đưa về chữ thường, không dấu (kể cả đ -> d), gộp khoảng trắng để so khớp tìm kiếm."""
    folded = remove_diacritics(text or '').replace('đ', 'd')
    return ' '.join(folded.split())


def student_search_filter(query_text):
    """Điều kiện lọc học sinh: chuỗi nằm ở bất kỳ đâu trong họ tên, hoặc trong mã học sinh.

    So khớp bằng Python vì SQLite không bỏ dấu được, còn cột normalized_name lưu
    không nhất quán (nhập từ Excel thì không dấu, thêm trên web thì vẫn còn dấu).
    """
    name_part = fold_search_text(query_text)
    code_part = (query_text or '').strip().lower()
    matched_ids = [
        student_id
        for student_id, name, code in db.session.query(Student.id, Student.name, Student.excel_student_id)
        if (name_part and name_part in fold_search_text(name))
        or (code_part and code_part in (code or '').lower())
    ]
    return Student.id.in_(matched_ids)


def build_current_url():
    query_string = request.query_string.decode('utf-8')
    if query_string:
        return f"{request.path}?{query_string}"
    return request.path


def redirect_back(default_endpoint, **values):
    return_to = request.form.get('return_to') or request.args.get('return_to')
    if return_to:
        parsed = urlsplit(return_to)
        if not parsed.scheme and not parsed.netloc and parsed.path.startswith('/'):
            return redirect(return_to)
    return redirect(url_for(default_endpoint, **values))


def expand_schedule_value(schedule_value, day_of_week=None):
    """Chuyển giá trị chọn trên form thành danh sách ca học.

    Nếu truyền day_of_week, ca không mở cho ngày đó sẽ bị loại bỏ
    (ví dụ: ca chiều chỉ hợp lệ vào Thứ Bảy).
    """
    if not schedule_value:
        return []
    if schedule_value == DOUBLE_SLOT_VALUE:
        slots = [TIME_SLOT_1, TIME_SLOT_2]
    else:
        slots = [schedule_value]
    if day_of_week is not None:
        allowed = set(get_time_slots_for_day(day_of_week))
        slots = [slot for slot in slots if slot in allowed]
    return slots


def build_student_slots_map(student_ids, day_of_week):
    if not student_ids or not day_of_week:
        return {}

    schedules = db.session.query(Schedule).filter(
        Schedule.student_id.in_(student_ids),
        Schedule.day_of_week == day_of_week
    ).all()

    student_slots_map = {}
    slot_order = ALL_TIME_SLOTS

    for schedule in schedules:
        student_slots_map.setdefault(schedule.student_id, []).append(schedule.time_slot)

    for student_id, slots in student_slots_map.items():
        student_slots_map[student_id] = sorted(
            slots,
            key=lambda slot: slot_order.index(slot) if slot in slot_order else 99
        )

    return student_slots_map


def get_grade_sort_value(grade_name):
    if not grade_name:
        return 999

    match = re.search(r'\d+', grade_name)
    if match:
        try:
            return int(match.group())
        except ValueError:
            return 999
    return 999


def sort_students_for_display(students_list):
    return sorted(
        students_list,
        key=lambda student: (
            get_grade_sort_value(student.grade),
            student.name.split()[-1] if student.name and student.name.split() else '',
            student.name or ''
        )
    )


def build_attendance_recorder_filter(user_id):
    return and_(
        Attendance.status == 'present',
        or_(
            and_(Attendance.update_by.isnot(None), Attendance.update_by == user_id),
            and_(Attendance.update_by.is_(None), Attendance.created_by == user_id)
        )
    )


def parse_optional_score(raw_value):
    if raw_value is None:
        return None

    raw_value = raw_value.strip()
    if not raw_value:
        return None

    if ',' in raw_value:
        raise ValueError('Score must use "." as the decimal separator.')

    if not TEST_SCORE_PATTERN.fullmatch(raw_value):
        raise ValueError('Score must be a number from 0 to 10.')

    score = float(raw_value)
    if score < 0 or score > 10:
        raise ValueError('Score must be a number from 0 to 10.')
    return score


def format_test_attempt_label(attempt_number):
    return f'Lần {attempt_number}'


def get_exam_attempt_numbers(exam_id):
    attempt_rows = db.session.query(TestScore.attempt_number).filter_by(
        test_exam_id=exam_id
    ).distinct().order_by(TestScore.attempt_number.asc()).all()
    return [attempt_number for (attempt_number,) in attempt_rows]


def build_test_attempt_labels(attempt_numbers):
    return {
        attempt_number: format_test_attempt_label(attempt_number)
        for attempt_number in attempt_numbers
    }


def add_attempts_to_exam(exam_id, student_ids, start_attempt, count=1):
    for offset in range(count):
        attempt_number = start_attempt + offset
        for student_id in student_ids:
            db.session.add(TestScore(
                test_exam_id=exam_id,
                student_id=student_id,
                attempt_number=attempt_number
            ))


def get_exam_student_ids(exam_id):
    return {
        student_id
        for (student_id,) in db.session.query(TestScore.student_id).filter_by(
            test_exam_id=exam_id
        ).distinct().all()
    }


def sync_exam_roster(exam):
    attempt_numbers = get_exam_attempt_numbers(exam.id)
    if not attempt_numbers:
        return {'added': 0, 'removed': 0}

    target_student_ids = {
        student.id
        for student in Student.query.filter_by(grade=exam.grade).all()
    }
    existing_student_ids = get_exam_student_ids(exam.id)

    missing_student_ids = sorted(target_student_ids - existing_student_ids)
    removed_student_ids = sorted(existing_student_ids - target_student_ids)

    for student_id in missing_student_ids:
        for attempt_number in attempt_numbers:
            db.session.add(TestScore(
                test_exam_id=exam.id,
                student_id=student_id,
                attempt_number=attempt_number
            ))

    if removed_student_ids:
        TestScore.query.filter(
            TestScore.test_exam_id == exam.id,
            TestScore.student_id.in_(removed_student_ids)
        ).delete(synchronize_session=False)

    return {
        'added': len(missing_student_ids),
        'removed': len(removed_student_ids)
    }


def sync_exams_for_grade(grade):
    if not grade:
        return {'added': 0, 'removed': 0, 'exam_count': 0}

    totals = {'added': 0, 'removed': 0, 'exam_count': 0}
    exams = TestExam.query.filter_by(grade=grade).all()

    for exam in exams:
        result = sync_exam_roster(exam)
        totals['added'] += result['added']
        totals['removed'] += result['removed']
        totals['exam_count'] += 1

    return totals


def build_sorted_test_rows(results, sort_by='name', sort_order='asc'):
    student_map = {
        student.id: student
        for student in Student.query.filter(Student.id.in_([result.student_id for result in results])).all()
    }

    rows = []
    for result in results:
        student = student_map.get(result.student_id)
        if not student:
            continue

        rows.append({
            'student': student,
            'result': result
        })

    if sort_by == 'score':
        if sort_order == 'asc':
            rows.sort(key=lambda row: (
                row['result'].score is None,
                row['result'].score if row['result'].score is not None else 0,
                row['student'].name or ''
            ))
        else:
            rows.sort(key=lambda row: (
                row['result'].score is None,
                -(row['result'].score if row['result'].score is not None else -1),
                row['student'].name or ''
            ))
    else:
        reverse_name = sort_order == 'desc'
        rows.sort(
            key=lambda row: (
                row['student'].name.split()[-1] if row['student'].name and row['student'].name.split() else '',
                row['student'].name or ''
            ),
            reverse=reverse_name
        )

    return rows

class Pagination:
    def __init__(self, page, per_page, total, items):
        self.page = page
        self.per_page = per_page
        self.total = total
        self.items = items
        self.pages = (total + per_page - 1) // per_page if total > 0 else 0

    @property
    def has_prev(self):
        return self.page > 1

    @property
    def prev_num(self):
        return self.page - 1

    @property
    def has_next(self):
        return self.page < self.pages

    @property
    def next_num(self):
        return self.page + 1

    def iter_pages(self, left_edge=2, right_edge=2, left_current=2, right_current=5):
        last = 0
        for num in range(1, self.pages + 1):
            if num <= left_edge or \
               (num > self.page - left_current - 1 and num < self.page + right_current) or \
               num > self.pages - right_edge:
                if last + 1 != num:
                    yield None
                yield num
                last = num

TEACHER_ATTENDANCE_SLOTS = [
    ('ca_chieu', TIME_SLOT_SAT_AFTERNOON),
    ('ca1', TIME_SLOT_1),
    ('ca2', TIME_SLOT_2),
]
TEACHER_SLOT_LABELS = {key: label for key, label in TEACHER_ATTENDANCE_SLOTS}
TEACHER_SLOT_SHORT_NAMES = {
    TIME_SLOT_SAT_AFTERNOON: 'Ca chiều',
    TIME_SLOT_1: 'Ca 1',
    TIME_SLOT_2: 'Ca 2',
}
TEACHER_SLOT_ORDER = {label: i for i, (_, label) in enumerate(TEACHER_ATTENDANCE_SLOTS)}
# Đánh dấu bản ghi điểm danh bù (cột note). Bản ghi bù chỉ tính công cho đúng giáo viên đó,
# KHÔNG làm ca thành "có diễn ra", nếu không các giáo viên khác sẽ bị tính nghỉ oan.
TEACHER_MAKEUP_NOTE = 'diem_danh_bu'


def is_makeup_record(record):
    return record is not None and record.note == TEACHER_MAKEUP_NOTE


def get_teacher_attendance_slots(target_date):
    """Các ca điểm danh giáo viên mở trong một ngày cụ thể."""
    allowed = set(get_time_slots_for_date(target_date))
    return [(key, label) for key, label in TEACHER_ATTENDANCE_SLOTS if label in allowed]


# --- Ngày nghỉ chung của trung tâm ----------------------------------------
def get_holiday_map(start_date=None, end_date=None):
    """Map date -> HolidayDate trong khoảng ngày (None = lấy tất cả)."""
    query = HolidayDate.query
    if start_date is not None:
        query = query.filter(HolidayDate.date >= start_date)
    if end_date is not None:
        query = query.filter(HolidayDate.date <= end_date)
    return {row.date: row for row in query.all()}


def get_holiday_dates(start_date=None, end_date=None):
    """Tập hợp các ngày nghỉ chung trong khoảng ngày."""
    return set(get_holiday_map(start_date, end_date))


def is_holiday(target_date):
    return HolidayDate.query.filter(HolidayDate.date == target_date).first() is not None


HOLIDAY_WEEKDAY_HEADERS = ['T2', 'T3', 'T4', 'T5', 'T6', 'T7', 'CN']


def build_holiday_month_grid(month, year):
    """Lưới chọn ngày nghỉ dạng lịch: mỗi tuần một hàng, cột T2..CN.

    Trả về (weeks, selected):
      - weeks   : danh sách tuần, mỗi tuần đúng 7 ô; ô None = ngày không thuộc tháng
      - selected: các ngày đang được đặt là ngày nghỉ, theo thứ tự tăng dần
    """
    last_day = calendar.monthrange(year, month)[1]
    holidays = get_holiday_map(date(year, month, 1), date(year, month, last_day))
    weekday_text = {1: 'T2', 2: 'T3', 3: 'T4', 4: 'T5', 5: 'T6', 6: 'T7', 7: 'CN'}

    weeks = []
    selected = []
    # monthcalendar: mỗi tuần 7 phần tử, 0 = ngày không thuộc tháng này
    for week in calendar.monthcalendar(year, month):
        row = []
        for day_num in week:
            if day_num == 0:
                row.append(None)
                continue
            current = date(year, month, day_num)
            record = holidays.get(current)
            cell = {
                'value': current.strftime('%Y-%m-%d'),
                'day': day_num,
                'label': f"{weekday_text[current.isoweekday()]} {day_num:02d}",
                'weekday': weekday_text[current.isoweekday()],
                'is_sunday': current.isoweekday() == 7,
                'checked': record is not None,
                'note': (record.note if record else '') or '',
            }
            row.append(cell)
            if cell['checked']:
                selected.append(cell)
        weeks.append(row)
    selected.sort(key=lambda c: c['day'])
    return weeks, selected


def save_holiday_dates(month, year, selected_dates, reason, actor_id):
    """Lưu ngày nghỉ của MỘT tháng (chỉ thêm/xoá trong phạm vi tháng đó)."""
    last_day = calendar.monthrange(year, month)[1]
    start, end = date(year, month, 1), date(year, month, last_day)
    existing = get_holiday_map(start, end)

    wanted = {d for d in selected_dates if start <= d <= end}
    changed = 0
    for day in wanted - set(existing):
        db.session.add(HolidayDate(date=day, note=reason or None, created_by=actor_id))
        changed += 1
    for day in set(existing) - wanted:
        db.session.delete(existing[day])
        changed += 1
    # Lý do CHỈ áp dụng cho ngày mới thêm; ngày đã có giữ nguyên lý do cũ
    # (muốn sửa lý do: bỏ tick ngày đó, lưu, rồi tick lại kèm lý do mới).

    db.session.commit()
    return changed


# --- Lịch đi làm cố định của giáo viên -------------------------------------
# Schedule.day_of_week: 2 = Thứ Hai ... 7 = Thứ Bảy (dùng chung với lịch học sinh)
WORK_SCHEDULE_DAYS = [2, 3, 4, 5, 6, 7]
WEEKDAY_LABELS = {2: 'Thứ 2', 3: 'Thứ 3', 4: 'Thứ 4', 5: 'Thứ 5', 6: 'Thứ 6', 7: 'Thứ 7'}


def get_teacher_schedule_map(teacher_ids=None):
    """Map teacher_id -> {day_of_week: set(time_slot)} từ bảng lịch đi làm."""
    query = TeacherWorkSchedule.query
    if teacher_ids is not None:
        if not teacher_ids:
            return {}
        query = query.filter(TeacherWorkSchedule.teacher_id.in_(list(teacher_ids)))
    schedule_map = {}
    for row in query.all():
        schedule_map.setdefault(row.teacher_id, {}).setdefault(row.day_of_week, set()).add(row.time_slot)
    return schedule_map


def scheduled_slots_for(teacher_id, target_date, schedule_map, day_slots=None, holidays=None):
    """Các ca giáo viên CÓ LỊCH làm trong một ngày cụ thể.

    day_slots: giới hạn trong tập ca cho trước (ví dụ các ca thực sự đã điểm danh);
    mặc định là toàn bộ ca mở của ngày đó.
    holidays : tập ngày nghỉ chung — ngày nghỉ thì không ai có lịch làm việc.
    Giáo viên chưa cấu hình lịch nào => coi như làm tất cả các ca (tương thích dữ liệu cũ).
    """
    if holidays is not None and target_date in holidays:
        return set()
    open_slots = set(get_time_slots_for_date(target_date)) if day_slots is None else set(day_slots)
    teacher_days = schedule_map.get(teacher_id)
    if not teacher_days:
        return open_slots
    day_of_week = ISO_DAY_TO_SCHEDULE_DAY.get(target_date.isoweekday())
    if day_of_week is None:
        return set()
    return set(teacher_days.get(day_of_week, set())) & open_slots


def build_work_schedule_grid():
    """Dữ liệu dựng bảng cài đặt lịch đi làm: mỗi giáo viên x mỗi thứ x mỗi ca."""
    teachers = get_attendance_teachers()
    schedule_map = get_teacher_schedule_map([t.id for t in teachers])

    rows = []
    for teacher in teachers:
        teacher_days = schedule_map.get(teacher.id, {})
        days = []
        for day in WORK_SCHEDULE_DAYS:
            selected = teacher_days.get(day, set())
            slots = []
            for slot_key, slot_label in TEACHER_ATTENDANCE_SLOTS:
                if slot_label not in get_time_slots_for_day(day):
                    continue
                slots.append({
                    'key': slot_key,
                    'label': TEACHER_SLOT_SHORT_NAMES.get(slot_label, slot_label),
                    'full_label': slot_label,
                    'checked': slot_label in selected,
                    'field': f'ws_{teacher.id}_{day}',
                })
            days.append({'day': day, 'label': WEEKDAY_LABELS[day], 'slots': slots})
        rows.append({
            'id': teacher.id,
            'name': teacher.label,
            'username': teacher.username,
            'days': days,
            'configured': bool(teacher_days),
            'total_slots': sum(len(v) for v in teacher_days.values()),
        })
    return rows


def save_work_schedule(selected_by_teacher_day, actor_id):
    """Ghi lại lịch đi làm. selected_by_teacher_day: {(teacher_id, day): set(slot_label)}."""
    teachers = get_attendance_teachers()
    teacher_ids = {t.id for t in teachers}
    existing = {
        (r.teacher_id, r.day_of_week, r.time_slot): r
        for r in TeacherWorkSchedule.query.filter(
            TeacherWorkSchedule.teacher_id.in_(list(teacher_ids))).all()
    } if teacher_ids else {}

    wanted = set()
    for (teacher_id, day), slots in selected_by_teacher_day.items():
        if teacher_id not in teacher_ids or day not in WORK_SCHEDULE_DAYS:
            continue
        allowed = set(get_time_slots_for_day(day))
        for slot_label in slots:
            if slot_label in allowed:
                wanted.add((teacher_id, day, slot_label))

    changed = 0
    for key in wanted - set(existing):
        db.session.add(TeacherWorkSchedule(
            teacher_id=key[0], day_of_week=key[1], time_slot=key[2], update_by=actor_id))
        changed += 1
    for key in set(existing) - wanted:
        db.session.delete(existing[key])
        changed += 1

    db.session.commit()
    return changed


def _sort_users_by_label(users):
    return sorted(users, key=lambda u: ((u.display_name or u.username or '').lower(), u.username or ''))


def get_teacher_users():
    """Danh sách tài khoản dùng cho bộ lọc người điểm danh (giáo viên + admin)."""
    return _sort_users_by_label(User.query.filter(User.role.in_(['admin', 'giaovien'])).all())


def get_attendance_teachers():
    """Danh sách giáo viên được điểm danh — KHÔNG gồm tài khoản admin."""
    return _sort_users_by_label(User.query.filter(User.role == 'giaovien').all())


def parse_date_arg(raw_value, default=None):
    """Chuyển chuỗi yyyy-mm-dd thành date; trả về default (mặc định hôm nay) nếu không hợp lệ."""
    if default is None:
        default = datetime.now().date()
    if not raw_value:
        return default
    try:
        return datetime.strptime(raw_value, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return default


def get_teacher_attendance_map(target_date):
    """Map (teacher_id, time_slot) -> TeacherAttendance cho một ngày."""
    records = TeacherAttendance.query.filter(TeacherAttendance.date == target_date).all()
    return {(r.teacher_id, r.time_slot): r for r in records}


def build_teacher_slot_rows(target_date):
    """Dữ liệu dựng form điểm danh của một ngày.

    Trả về (groups, late_row):
      - groups  : mỗi ca một nhóm "có mặt" (Ca 1 / Ca 2)
      - late_row: MỘT dòng "đi làm muộn" dùng chung cho cả ngày, không chia theo ca
    """
    marks = get_teacher_attendance_map(target_date)
    teachers = get_attendance_teachers()
    schedule_map = get_teacher_schedule_map([t.id for t in teachers])
    holidays = get_holiday_dates(target_date, target_date)

    groups = []
    for slot_key, slot_label in get_teacher_attendance_slots(target_date):
        slot_teachers = []
        scheduled_names = []
        has_record = False
        has_scheduled = False
        for t in teachers:
            record = marks.get((t.id, slot_label))
            is_scheduled = slot_label in scheduled_slots_for(
                t.id, target_date, schedule_map, holidays=holidays)
            if record is not None and not is_makeup_record(record):
                has_record = True
            # Chỉ lịch ĐÃ cấu hình mới được dùng để tự bật ca; giáo viên chưa cấu hình
            # được coi là làm mọi ca nên không thể dùng làm căn cứ "ca này có diễn ra".
            if is_scheduled and schedule_map.get(t.id):
                has_scheduled = True
                scheduled_names.append(t.label)
            is_present = bool(record.is_present) if record is not None else False
            # Không có lịch ca này => không hiện trong danh sách (thêm bằng "Điểm danh bù").
            # Người ĐANG được ghi có mặt thì phải hiện, nếu không lần lưu sau sẽ mất công.
            if not is_scheduled and not is_present:
                continue
            slot_teachers.append({
                'id': t.id,
                'name': t.label,
                'is_present': is_present,
                'is_scheduled': is_scheduled,
                'is_makeup': is_present and is_makeup_record(record),
            })
        groups.append({
            'key': slot_key,
            'label': slot_label,
            'teachers': slot_teachers,
            'scheduled_names': scheduled_names,
            # Ca được mở mặc định khi có giáo viên theo lịch hoặc đã có dữ liệu điểm danh
            'is_active': has_record or has_scheduled,
        })

    late_row = []
    for t in teachers:
        is_late = any(r.is_late for (tid, _), r in marks.items() if tid == t.id)
        is_present_today = any(r.is_present for (tid, _), r in marks.items() if tid == t.id)
        works_today = bool(scheduled_slots_for(t.id, target_date, schedule_map, holidays=holidays))
        if not (works_today or is_late or is_present_today):
            continue
        late_row.append({
            'id': t.id,
            'name': t.label,
            'is_late': is_late,
        })

    return groups, late_row


def save_teacher_attendance(target_date, present_by_slot, late_ids, actor_id, active_slot_keys=None):
    """Lưu điểm danh giáo viên cho 1 ngày.

    - present_by_slot: {slot_key: set(teacher_id)} — có mặt, tách theo từng ca.
    - late_ids       : set(teacher_id) — đi làm muộn, tính theo NGÀY (không chia ca);
                       cờ này được ghi lên mọi bản ghi của giáo viên đó trong ngày.
    - active_slot_keys: set(slot_key) — các ca THỰC SỰ DIỄN RA trong ngày (admin tick).
      Ca không nằm trong tập này coi như không diễn ra, xoá bản ghi của ca đó (nếu có).
      Truyền None để giữ hành vi cũ: ca có ít nhất 1 giáo viên có mặt mới được ghi
      (chỉ dùng cho code gọi cũ — giao diện luôn truyền cờ tường minh, nhờ vậy ca chỉ
      có đúng 1 giáo viên và giáo viên đó nghỉ vẫn được lưu lại thành ngày nghỉ).
    - Bản ghi điểm danh bù không làm ca thành "có diễn ra": còn tick thì giữ, bỏ tick thì xoá.
    """
    teachers = get_attendance_teachers()
    existing = get_teacher_attendance_map(target_date)
    now = datetime.utcnow()
    changed = 0

    for slot_key, slot_label in get_teacher_attendance_slots(target_date):
        present_ids = present_by_slot.get(slot_key, set())
        makeup_ids = {t.id for t in teachers if is_makeup_record(existing.get((t.id, slot_label)))}
        regular_present = present_ids - makeup_ids
        # Ca được ghi nhận khi admin tick "có diễn ra" HOẶC có ít nhất 1 giáo viên
        # được tick có mặt (tick có mặt không bao giờ bị cờ ca xoá mất).
        if active_slot_keys is None:
            slot_has_data = bool(regular_present)
        else:
            slot_has_data = (slot_key in active_slot_keys) or bool(regular_present)

        for teacher in teachers:
            record = existing.get((teacher.id, slot_label))

            keep_makeup = teacher.id in makeup_ids and teacher.id in present_ids
            if not slot_has_data and not keep_makeup:
                if record is not None:
                    db.session.delete(record)
                    changed += 1
                continue

            is_present = teacher.id in present_ids
            is_late = teacher.id in late_ids

            if record is None:
                db.session.add(TeacherAttendance(
                    teacher_id=teacher.id, date=target_date, time_slot=slot_label,
                    is_present=is_present, is_late=is_late,
                    created_by=actor_id, created_at=now
                ))
                changed += 1
            elif record.is_present != is_present or record.is_late != is_late:
                record.is_present = is_present
                record.is_late = is_late
                if not is_present and is_makeup_record(record):
                    record.note = None
                record.update_by = actor_id
                record.updated_at = now
                changed += 1

    db.session.commit()
    return changed


def add_teacher_makeup(teacher_id, target_date, slot_label, actor_id):
    """Điểm danh bù: ghi có mặt cho MỘT giáo viên ở một ca, không đụng tới người khác.

    Trả về False nếu giáo viên đã được ghi có mặt ca đó.
    """
    day_records = TeacherAttendance.query.filter_by(teacher_id=teacher_id, date=target_date).all()
    record = next((r for r in day_records if r.time_slot == slot_label), None)
    if record is not None and record.is_present:
        return False
    if record is None:
        db.session.add(TeacherAttendance(
            teacher_id=teacher_id, date=target_date, time_slot=slot_label, is_present=True,
            is_late=any(r.is_late for r in day_records),  # đi muộn tính chung cả ngày
            note=TEACHER_MAKEUP_NOTE, created_by=actor_id, created_at=datetime.utcnow()))
    else:
        # Ca đã điểm danh và người này đang bị ghi vắng: chỉ sửa thành có mặt
        record.is_present = True
        record.update_by = actor_id
        record.updated_at = datetime.utcnow()
    db.session.commit()
    return True


def build_teacher_attendance_stats(start_date, end_date):
    """Thống kê chuyên cần giáo viên theo CA trong khoảng ngày.

    - Một (ngày, ca) được coi là ca có diễn ra nếu đã có bản ghi điểm danh của ca đó
      (không kể bản ghi điểm danh bù: chỉ cộng ca đi làm cho người được bù).
    - Số ca theo lịch = các ca đã diễn ra MÀ giáo viên có lịch đi làm (xem
      TeacherWorkSchedule). Giáo viên chưa cấu hình lịch => tính tất cả các ca.
    - Số ca đi làm  = số ca được tick có mặt (kể cả ca dạy thay ngoài lịch).
    - Số ca nghỉ    = số ca theo lịch mà giáo viên không có mặt.
    - Nghỉ cả ngày  = ngày giáo viên có lịch nhưng không đi ca nào theo lịch.
    - Ngày nghỉ chung của trung tâm (HolidayDate) bị loại khỏi toàn bộ cách tính:
      không tính ca theo lịch, không ai bị tính nghỉ ngày đó.
    - Số ngày nghỉ (quy đổi) = tổng theo từng ngày của (số ca nghỉ / số ca theo lịch),
      nên nghỉ 1 trong 2 ca của một ngày = 0.5 ngày. Đây là số dùng cho bảng lương.
    """
    records = TeacherAttendance.query.filter(
        TeacherAttendance.date >= start_date,
        TeacherAttendance.date <= end_date
    ).all()
    teachers_list = get_attendance_teachers()
    schedule_map = get_teacher_schedule_map([t.id for t in teachers_list])
    holiday_map = get_holiday_map(start_date, end_date)
    holidays = set(holiday_map)

    # Các ca thực sự đã điểm danh, nhóm theo ngày — bỏ qua ngày nghỉ chung
    slots_by_day = {}
    for r in records:
        if r.date in holidays or is_makeup_record(r):
            continue
        slots_by_day.setdefault(r.date, set()).add(r.time_slot)

    marked_days = sorted(slots_by_day)
    total_days = len(marked_days)
    total_slots = sum(len(v) for v in slots_by_day.values())

    per_teacher = {}
    present_slots_by_day = {}  # (teacher_id, date) -> set(ca đã đi làm)
    late_days = {}             # teacher_id -> set(ngày đi làm muộn)
    makeups = {}               # teacher_id -> [(ngày, ca)] điểm danh bù
    for r in records:
        bucket = per_teacher.setdefault(r.teacher_id, {'present': 0})
        if r.is_present:
            bucket['present'] += 1
            present_slots_by_day.setdefault((r.teacher_id, r.date), set()).add(r.time_slot)
            if is_makeup_record(r):
                makeups.setdefault(r.teacher_id, []).append((r.date, r.time_slot))
        if r.is_late:
            late_days.setdefault(r.teacher_id, set()).add(r.date)

    def slot_short(label):
        return TEACHER_SLOT_SHORT_NAMES.get(label, label)

    stats = []
    for teacher in teachers_list:
        bucket = per_teacher.get(teacher.id, {'present': 0})
        teacher_late_days = sorted(late_days.get(teacher.id, set()))

        # Chi tiết từng ngày nghỉ: cả ngày / chỉ Ca 1 / chỉ Ca 2 — chỉ xét ca có trong lịch
        absent_days = []
        absent_slots = 0
        scheduled_slots_count = 0
        absent_day_fraction = 0.0
        full_day_off = 0
        for day in marked_days:
            day_slots = slots_by_day[day]
            scheduled = scheduled_slots_for(teacher.id, day, schedule_map, day_slots,
                                            holidays=holidays)
            if not scheduled:
                continue  # Hôm đó giáo viên không có lịch làm việc => không tính nghỉ
            scheduled_slots_count += len(scheduled)
            attended = present_slots_by_day.get((teacher.id, day), set())
            missing = scheduled - attended
            if not missing:
                continue
            absent_slots += len(missing)
            absent_day_fraction += len(missing) / len(scheduled)
            if not (attended & scheduled):
                full_day_off += 1
                kind, text = 'full', 'Cả ngày'
            else:
                kind = 'slot'
                text = ', '.join(
                    slot_short(sl) for sl in sorted(missing, key=lambda x: TEACHER_SLOT_ORDER.get(x, 99))
                )
            absent_days.append({
                'date': day,
                'date_text': day.strftime('%d/%m'),
                'kind': kind,
                'text': text,
            })

        stats.append({
            'id': teacher.id,
            'name': teacher.label,
            'username': teacher.username,
            'role': teacher.role,
            'present_count': bucket['present'],
            'makeup_texts': [
                f"{d.strftime('%d/%m')} {slot_short(sl)}"
                for d, sl in sorted(makeups.get(teacher.id, []), key=lambda x: (x[0], TEACHER_SLOT_ORDER.get(x[1], 99)))
            ],
            'late_count': len(teacher_late_days),
            'late_days': [{'date': d, 'date_text': d.strftime('%d/%m')} for d in teacher_late_days],
            'absent_count': absent_slots,
            'scheduled_count': scheduled_slots_count,
            'absent_day_count': round(absent_day_fraction, 2),
            'full_day_off_count': full_day_off,
            'absent_days': absent_days,
            'has_custom_schedule': bool(schedule_map.get(teacher.id)),
            'holiday_count': len(holidays),
        })
    return stats, total_slots, total_days, marked_days


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or current_user.role != 'admin':
            flash('Bạn không có quyền truy cập trang này.', 'danger')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

# Custom Jinja2 zip filter
def zip_filter(a, b):
    return zip(a, b)


def vnd_filter(value):
    """Định dạng tiền VND: 5000000 -> '5.000.000'. None/rỗng -> '—'."""
    if value is None or value == '':
        return '—'
    try:
        return f'{int(round(float(value))):,}'.replace(',', '.')
    except (TypeError, ValueError):
        return '—'


def daynum_filter(value):
    """Số ngày: bỏ phần thập phân nếu là số nguyên (2.0 -> '2', 1.5 -> '1,5')."""
    if value is None or value == '':
        return '—'
    try:
        number = float(value)
    except (TypeError, ValueError):
        return '—'
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return f'{number:g}'.replace('.', ',')


app = Flask(__name__, instance_relative_config=True)
app.jinja_env.filters['zip'] = zip_filter
app.jinja_env.filters['vnd'] = vnd_filter
app.jinja_env.filters['daynum'] = daynum_filter
app.config['SECRET_KEY'] = 'lopcophuong@2026'
# Ghi nhớ đăng nhập: cookie remember của Flask-Login có hiệu lực 15 ngày
app.config['REMEMBER_COOKIE_DURATION'] = timedelta(days=15)
app.config['REMEMBER_COOKIE_HTTPONLY'] = True
app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + os.path.join(app.instance_path, 'attendance.db')
print(f"SQLALCHEMY_DATABASE_URI: {app.config['SQLALCHEMY_DATABASE_URI']}")
app.config['SQLALCHEMY_BINDS'] = {
    'students': 'sqlite:///' + os.path.join(app.instance_path, 'students.db'),
    'attendance': 'sqlite:///' + os.path.join(app.instance_path, 'attendance.db')
}
print(f"SQLALCHEMY_BINDS: {app.config['SQLALCHEMY_BINDS']}")
app.config['UPLOAD_FOLDER'] = 'uploads'

if not os.path.exists(app.config['UPLOAD_FOLDER']):
    os.makedirs(app.config['UPLOAD_FOLDER'])

db.init_app(app)

with app.app_context():
    instance_path = app.instance_path
    if not os.path.exists(os.path.join(instance_path, 'attendance.db')) or \
       not os.path.exists(os.path.join(instance_path, 'students.db')):
        db.create_all()
        print("Database tables created/updated by app.py on startup.")
    else:
        print("Database files already exist. Skipping db.create_all() in app.py.")

import re
def _sqlite_regexp_replace(expr, pattern, repl):
    return re.sub(pattern, repl, expr)

with app.app_context():
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    @event.listens_for(Engine, "connect")
    def set_sqlite_regexp(dbapi_connection, connection_record):
        dbapi_connection.create_function("regexp_replace", 3, _sqlite_regexp_replace)

# ============== BACKUP SCHEDULER ==============
scheduler = BackgroundScheduler()

def schedule_backup():
    """Chạy backup (được gọi bởi scheduler)"""
    print("\n" + "="*50)
    print("🔄 Bắt đầu backup tự động...")
    print("="*50)
    backup_databases()
    print("="*50 + "\n")

# Schedule backup mỗi tuần vào Thứ Hai lúc 00:00
try:
    scheduler.add_job(
        func=schedule_backup,
        trigger="cron",
        day_of_week="0",  # Thứ Hai (0 = Mon, 6 = Sun)
        hour=0,
        minute=0,
        id="weekly_backup",
        name="Weekly Database Backup"
    )
    scheduler.start()
    print("✅ Scheduler backup đã được khởi động (mỗi Thứ Hai 00:00)")
    
    # Đảm bảo scheduler dừng khi app đóng
    atexit.register(lambda: scheduler.shutdown())
except Exception as e:
    print(f"⚠️  Lỗi khởi động scheduler: {str(e)}")

# ============== END BACKUP SCHEDULER ==============

login_manager = LoginManager(app)
login_manager.login_view = 'login'

@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))

def redirect_home():
    """Màn hình đầu tiên sau khi vào trang: Điểm danh (vai trò khác không có quyền thì về trang chủ)."""
    if current_user.role in ['admin', 'giaovien']:
        return redirect(url_for('take_attendance'))
    return redirect(url_for('dashboard'))


# Main routes
@app.route('/')
def index():
    if current_user.is_authenticated:
        return redirect_home()
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect_home()

    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        user = db.session.query(User).filter_by(username=username).first()

        if user and check_password_hash(user.password, password):
            remember = request.form.get('remember') == 'on'
            login_user(user, remember=remember, duration=app.config['REMEMBER_COOKIE_DURATION'])
            return redirect_home()
        flash('Invalid username or password', 'danger')
    return render_template('login.html')

@app.route('/dashboard')
@login_required
def dashboard():
    current_date = datetime.now().date()

    # Get month and year from request, default to current
    try:
        selected_month = int(request.args.get('month', current_date.month))
        selected_year = int(request.args.get('year', current_date.year))
    except ValueError:
        selected_month = current_date.month
        selected_year = current_date.year

    # Basic validation
    if not (1 <= selected_month <= 12):
        selected_month = current_date.month

    # Create start date for the selected month
    start_of_month = date(selected_year, selected_month, 1)

    # Determine end date
    if selected_month == current_date.month and selected_year == current_date.year:
        # If current month, query up to today
        end_date = current_date
    else:
        # If past/future month, query up to the last day of that month
        last_day = calendar.monthrange(selected_year, selected_month)[1]
        end_date = date(selected_year, selected_month, last_day)

    # --- NEW LOGIC FOR CALCULATING ABSENCES ---

    # 1. Get all attendance records for the selected month/period
    # This tells us which sessions (date + time_slot) actually happened
    attendance_records = db.session.query(Attendance).filter(
        Attendance.date >= start_of_month,
        Attendance.date <= end_date
    ).all()

    # Identify all unique sessions that occurred
    # Format: (date_obj, time_slot_string)
    occurred_sessions = set()

    # Map (student_id, date, time_slot) -> status
    student_attendance_map = {}

    for record in attendance_records:
        occurred_sessions.add((record.date, record.time_slot))
        student_attendance_map[(record.student_id, record.date, record.time_slot)] = record.status

    # 2. Get all students and their schedules
    all_students = Student.query.options(db.joinedload(Student.schedules)).all()

    # 2.1 Get actual present counts for all students in this period (to handle make-up sessions)
    actual_present_counts = db.session.query(
        Attendance.student_id, func.count(Attendance.id)
    ).filter(
        Attendance.date >= start_of_month,
        Attendance.date <= end_date,
        Attendance.status == 'present'
    ).group_by(Attendance.student_id).all()
    actual_present_map = {s_id: count for s_id, count in actual_present_counts}

    # 3. Calculate absences for each student
    student_absence_counts = {} # student_id -> count

    for student in all_students:
        required_sessions_count = 0

        # Convert student's schedule to a more usable format: {day_of_week: [time_slots]}
        student_schedules = {}
        for sched in student.schedules:
            if sched.day_of_week not in student_schedules:
                student_schedules[sched.day_of_week] = []
            student_schedules[sched.day_of_week].append(sched.time_slot)

        # Count sessions that occurred and were in the student's schedule
        for sess_date, sess_slot in occurred_sessions:
            iso_day = sess_date.isoweekday()
            db_day = iso_day + 1 if iso_day < 7 else None

            if db_day and db_day in student_schedules:
                if sess_slot in student_schedules[db_day]:
                    required_sessions_count += 1

        # Actual sessions attended (including make-ups)
        actual_present = actual_present_map.get(student.id, 0)

        # Absences = Required - Actual (but not less than 0)
        absence_count = max(0, required_sessions_count - actual_present)

        if absence_count >= 2:
            student_absence_counts[student.id] = absence_count

    # 4. Prepare data for display
    student_data = []
    # Filter students who have >= 1 absence
    students_with_absences = [s for s in all_students if s.id in student_absence_counts]

    for s in students_with_absences:
        student_data.append({
            'id': s.id,
            'name': s.name,
            'grade': s.grade,
            'school': s.school,
            'schedules': s.schedules,
            'father_phone': s.father_phone,
            'mother_phone': s.mother_phone,
            'absence_count': student_absence_counts[s.id]
        })

    # Sort by absence_count descending
    student_data.sort(key=lambda x: x['absence_count'], reverse=True)

    # Pagination
    page = request.args.get('page', 1, type=int)
    per_page = 25
    total = len(student_data)
    start = (page - 1) * per_page
    end = start + per_page
    paginated_data = student_data[start:end]

    pagination = Pagination(page, per_page, total, paginated_data)

    # Prepare filter options
    months = [{'value': i, 'name': f'Tháng {i}'} for i in range(1, 13)]
    # Create years list from current year down to 2023
    years = range(current_date.year, 2022, -1)

    # --- Điểm danh giáo viên nhanh trên dashboard ---
    quick_date = parse_date_arg(request.args.get('ta_date'), current_date)
    teacher_quick_groups, teacher_quick_late_row = build_teacher_slot_rows(quick_date)
    has_teacher_accounts = bool(get_attendance_teachers())
    can_edit_teacher_attendance = current_user.role == 'admin'

    return render_template('dashboard.html',
                           students=paginated_data,
                           pagination=pagination,
                           datetime=datetime,
                           start_date=start_of_month,
                           end_date=end_date,
                           selected_month=selected_month,
                           selected_year=selected_year,
                           months=months,
                           years=years,
                           teacher_quick_groups=teacher_quick_groups,
                           teacher_quick_late_row=teacher_quick_late_row,
                           can_edit_teacher_attendance=can_edit_teacher_attendance,
                           has_teacher_accounts=has_teacher_accounts,
                           teacher_quick_date=quick_date.strftime('%Y-%m-%d'),
                           current_url=build_current_url())

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

# User Management Routes (Admin only)
@app.route('/users')
@login_required
def users():
    if current_user.role != 'admin':
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)
    all_users = db.session.query(User).all()
    return render_template('users.html', users=all_users)

@app.route('/user/add', methods=['GET', 'POST'])
@login_required
def add_user():
    if current_user.role != 'admin':
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)
    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        role = request.form['role']
        display_name = (request.form.get('display_name') or '').strip() or None

        if db.session.query(User).filter_by(username=username).first():
            flash('Tên đăng nhập đã tồn tại.', 'danger')
            return redirect(url_for('add_user'))

        new_user = User(username=username, display_name=display_name, password=generate_password_hash(password), role=role, is_admin=(role == 'admin'))
        db.session.add(new_user)
        db.session.commit()
        flash(f'Người dùng {username} đã được thêm thành công.', 'success')
        return redirect(url_for('users'))

    return render_template('user_form.html')

@app.route('/user/edit/<int:user_id>', methods=['GET', 'POST'])
@login_required
def edit_user(user_id):
    if current_user.role != 'admin':
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)
    user = db.session.query(User).get_or_404(user_id)
    if request.method == 'POST':
        user.username = request.form['username']
        user.display_name = (request.form.get('display_name') or '').strip() or None
        if 'password' in request.form and request.form['password']:
            user.password = generate_password_hash(request.form['password'])
        user.role = request.form['role']
        user.is_admin = (user.role == 'admin')
        db.session.commit()
        flash(f'Người dùng {user.username} đã được cập nhật thành công.', 'success')
        return redirect(url_for('users'))
    return render_template('user_form.html', user=user)

@app.route('/user/delete/<int:user_id>', methods=['POST'])
@login_required
def delete_user(user_id):
    if current_user.role != 'admin':
        flash('Bạn không có quyền thực hiện hành động này.', 'danger')
        abort(403)
    user = db.session.query(User).get_or_404(user_id)
    if user.id == current_user.id:
        flash('Bạn không thể tự xóa tài khoản của mình.', 'danger')
        return redirect(url_for('users'))
    db.session.delete(user)
    db.session.commit()
    flash(f'Người dùng {user.username} đã được xóa.', 'success')
    return redirect(url_for('users'))

# ---------------------------------------------------------------------------
# Điểm danh giáo viên
# ---------------------------------------------------------------------------
@app.route('/teacher_attendance', methods=['GET'])
@login_required
def teacher_attendance():
    today = datetime.now().date()
    selected_date = parse_date_arg(request.args.get('date'), today)

    try:
        selected_month = int(request.args.get('month', selected_date.month))
        selected_year = int(request.args.get('year', selected_date.year))
    except (TypeError, ValueError):
        selected_month, selected_year = selected_date.month, selected_date.year
    if not (1 <= selected_month <= 12):
        selected_month = selected_date.month

    start_of_month = date(selected_year, selected_month, 1)
    last_day = calendar.monthrange(selected_year, selected_month)[1]
    end_of_month = date(selected_year, selected_month, last_day)

    teacher_groups, teacher_late_row = build_teacher_slot_rows(selected_date)
    selected_holiday = get_holiday_map(selected_date, selected_date).get(selected_date)
    month_holidays = sorted(get_holiday_map(start_of_month, end_of_month).items())
    has_teacher_accounts = bool(get_attendance_teachers())
    can_edit_teacher_attendance = current_user.role == 'admin'

    stats, total_marked_slots, total_marked_days, marked_days = build_teacher_attendance_stats(
        start_of_month, end_of_month)

    months = [{'value': i, 'name': f'Tháng {i}'} for i in range(1, 13)]
    years = range(today.year + 1, 2022, -1)

    return render_template('teacher_attendance.html',
                           selected_date=selected_date.strftime('%Y-%m-%d'),
                           teacher_groups=teacher_groups,
                           teacher_late_row=teacher_late_row,
                           selected_holiday=selected_holiday,
                           month_holidays=[{'date_text': d.strftime('%d/%m'), 'note': (r.note or '')}
                                           for d, r in month_holidays],
                           weekday_labels=WEEKDAY_LABELS,
                           can_edit_teacher_attendance=can_edit_teacher_attendance,
                           has_teacher_accounts=has_teacher_accounts,
                           makeup_teachers=get_attendance_teachers(),
                           makeup_slots=[
                               {'key': key, 'parts': label.split(': '),
                                'day_only': next(iter(DAY_ONLY_TIME_SLOTS.get(label, [])), None)}
                               for key, label in TEACHER_ATTENDANCE_SLOTS],
                           stats=stats,
                           total_marked_slots=total_marked_slots,
                           total_marked_days=total_marked_days,
                           marked_days=marked_days,
                           start_date=start_of_month,
                           end_date=end_of_month,
                           selected_month=selected_month,
                           selected_year=selected_year,
                           months=months,
                           years=years,
                           current_url=build_current_url())


@app.route('/teacher_attendance/save', methods=['POST'])
@login_required
def save_teacher_attendance_route():
    if current_user.role != 'admin':
        flash('Bạn chỉ có quyền xem điểm danh giáo viên, không được cập nhật.', 'danger')
        abort(403)

    target_date = parse_date_arg(request.form.get('date'))

    def to_int_set(values):
        result = set()
        for v in values:
            try:
                result.add(int(v))
            except (TypeError, ValueError):
                continue
        return result

    present_by_slot = {
        slot_key: to_int_set(request.form.getlist(f'present_{slot_key}'))
        for slot_key, _ in get_teacher_attendance_slots(target_date)
    }
    late_ids = to_int_set(request.form.getlist('late_teacher_ids'))
    active_slot_keys = set(request.form.getlist('active_slots'))

    save_teacher_attendance(target_date, present_by_slot, late_ids, current_user.id,
                            active_slot_keys=active_slot_keys)
    flash(f"Đã lưu điểm danh giáo viên ngày {target_date.strftime('%d/%m/%Y')}.", 'success')
    return redirect_back('teacher_attendance', date=target_date.strftime('%Y-%m-%d'))


@app.route('/teacher_attendance/makeup', methods=['POST'])
@login_required
def add_teacher_makeup_route():
    if current_user.role != 'admin':
        flash('Bạn chỉ có quyền xem điểm danh giáo viên, không được cập nhật.', 'danger')
        abort(403)

    teacher = next((t for t in get_attendance_teachers()
                    if str(t.id) == request.form.get('teacher_id', '')), None)
    try:
        target_date = datetime.strptime(request.form.get('makeup_date', ''), '%Y-%m-%d').date()
    except ValueError:
        target_date = None
    slot_label = dict(get_teacher_attendance_slots(target_date)).get(request.form.get('slot_key')) if target_date else None
    if teacher is None or slot_label is None:
        flash('Chưa lưu điểm danh bù: hãy chọn đủ giáo viên, ngày và ca có mở trong ngày đó.', 'danger')
        return redirect_back('teacher_attendance')

    where = f"{teacher.label} - {TEACHER_SLOT_SHORT_NAMES[slot_label]} ngày {target_date.strftime('%d/%m/%Y')}"
    if add_teacher_makeup(teacher.id, target_date, slot_label, current_user.id):
        flash(f'Đã điểm danh bù: {where}.', 'success')
    else:
        flash(f'Không cần bù, đã có mặt từ trước: {where}.', 'info')
    # Mở đúng ngày vừa bù để thấy kết quả
    return redirect(url_for('teacher_attendance', date=target_date.strftime('%Y-%m-%d')))


# ---------------------------------------------------------------------------
# Quản lý lương giáo viên
# ---------------------------------------------------------------------------
def parse_money(raw_value, default=0):
    """Đọc số tiền người dùng nhập: chấp nhận '5.000.000', '5,000,000', '5000000'."""
    if raw_value is None:
        return default
    digits = re.sub(r'[^0-9]', '', str(raw_value))
    if not digits:
        return default
    try:
        return int(digits)
    except ValueError:
        return default


def parse_optional_int(raw_value):
    if raw_value is None or str(raw_value).strip() == '':
        return None
    digits = re.sub(r'[^0-9]', '', str(raw_value))
    if not digits:
        return None
    try:
        return int(digits)
    except ValueError:
        return None


def parse_optional_float(raw_value):
    if raw_value is None or str(raw_value).strip() == '':
        return None
    text = str(raw_value).strip().replace(',', '.')
    try:
        value = float(text)
    except ValueError:
        return None
    if value < 0:
        return None
    return round(value, 2)


def get_salary_config_map():
    return {c.teacher_id: c for c in TeacherSalaryConfig.query.all()}


def get_monthly_salary_map(month, year):
    rows = TeacherMonthlySalary.query.filter(
        TeacherMonthlySalary.month == month,
        TeacherMonthlySalary.year == year
    ).all()
    return {r.teacher_id: r for r in rows}


def get_auto_absent_days(month, year):
    """Dữ liệu chuyên cần của tháng, lấy sang từ phần điểm danh giáo viên.

    Trả về map teacher_id -> dòng thống kê (số ngày nghỉ quy đổi, chi tiết ngày nghỉ,
    số ngày đi muộn...) để dựng cả bảng lương lẫn phiếu lương chi tiết.
    """
    last_day = calendar.monthrange(year, month)[1]
    stats, _, _, _ = build_teacher_attendance_stats(date(year, month, 1), date(year, month, last_day))
    return {row['id']: row for row in stats}


def build_salary_rows(month, year):
    """Bảng lương của tất cả giáo viên trong một tháng.

    Công thức:
      Lương trừ ngày nghỉ = Lương cứng x (Số ngày nghỉ / Số ngày làm việc trong tháng)
      Lương chuyên cần chỉ được nhận khi Số ngày nghỉ = 0
      Thực nhận = Lương cứng + Lương chuyên cần (nếu đủ điều kiện) − Lương trừ ngày nghỉ
    Thiếu "Số ngày làm việc trong tháng" => không tính được, trả về None để hiển thị "—".
    """
    teachers = get_attendance_teachers()
    configs = get_salary_config_map()
    monthlies = get_monthly_salary_map(month, year)
    attendance_stats = get_auto_absent_days(month, year)

    rows = []
    for teacher in teachers:
        config = configs.get(teacher.id)
        monthly = monthlies.get(teacher.id)

        # Lương của tháng được chốt lại khi lưu lần đầu; chưa lưu thì lấy theo cấu hình
        base = monthly.base_salary if monthly and monthly.base_salary is not None else (config.base_salary if config else 0)
        diligence = monthly.diligence_salary if monthly and monthly.diligence_salary is not None else (config.diligence_salary if config else 0)
        base = max(0, int(base or 0))
        diligence = max(0, int(diligence or 0))

        working_days = monthly.working_days if monthly else None
        attendance_row = attendance_stats.get(teacher.id) or {}
        auto_value = round(float(attendance_row.get('absent_day_count', 0) or 0), 2)
        override = monthly.absent_days_override if monthly else None
        absent_days = round(float(override if override is not None else auto_value), 2)

        if working_days and working_days > 0:
            deduction = int(round(base * absent_days / working_days))
            deduction = max(0, min(deduction, base))
            diligence_paid = diligence if absent_days == 0 else 0
            net = base + diligence_paid - deduction
            computable = True
        else:
            deduction = None
            diligence_paid = None
            net = None
            computable = False

        rows.append({
            'id': teacher.id,
            'name': teacher.label,
            'username': teacher.username,
            'base_salary': base,
            'diligence_salary': diligence,
            'config_base': config.base_salary if config else 0,
            'config_diligence': config.diligence_salary if config else 0,
            'working_days': working_days,
            'absent_days': absent_days,
            'auto_absent_days': auto_value,
            'is_absent_overridden': override is not None,
            # Chi tiết lấy từ điểm danh, dùng cho phiếu lương gửi giáo viên
            'absent_detail': [
                {'date_text': d['date_text'], 'text': d['text']}
                for d in attendance_row.get('absent_days', [])
            ],
            'present_count': attendance_row.get('present_count', 0),
            'scheduled_count': attendance_row.get('scheduled_count', 0),
            'late_count': attendance_row.get('late_count', 0),
            'late_days_text': ', '.join(
                d['date_text'] for d in attendance_row.get('late_days', [])
            ),
            'deduction': deduction,
            'diligence_paid': diligence_paid,
            'net_salary': net,
            'computable': computable,
            'is_locked': bool(monthly and monthly.base_salary is not None),
            'note': (monthly.note if monthly else None) or '',
        })
    return rows


@app.route('/teacher_attendance/work_schedule', methods=['POST'])
@login_required
@admin_required
def save_work_schedule_route():
    """Lưu lịch đi làm cố định của từng giáo viên (thứ + ca)."""
    selected = {}
    for teacher in get_attendance_teachers():
        for day in WORK_SCHEDULE_DAYS:
            values = request.form.getlist(f'ws_{teacher.id}_{day}')
            selected[(teacher.id, day)] = {
                TEACHER_SLOT_LABELS[v] for v in values if v in TEACHER_SLOT_LABELS
            }
    changed = save_work_schedule(selected, current_user.id)
    if changed:
        flash(f'Đã cập nhật lịch đi làm của giáo viên ({changed} thay đổi).', 'success')
    else:
        flash('Lịch đi làm không có thay đổi nào.', 'info')
    return redirect_back('salary_management')


@app.route('/salary/holidays', methods=['POST'])
@login_required
@admin_required
def save_holidays_route():
    """Lưu danh sách ngày nghỉ chung của một tháng."""
    month, year = _resolve_salary_period()
    reason = (request.form.get('holiday_reason') or '').strip()[:200]

    selected = []
    for raw in request.form.getlist('holiday_dates'):
        try:
            selected.append(datetime.strptime(raw, '%Y-%m-%d').date())
        except (ValueError, TypeError):
            continue

    changed = save_holiday_dates(month, year, selected, reason, current_user.id)
    if changed:
        flash(f'Đã cập nhật ngày nghỉ tháng {month}/{year} ({len(selected)} ngày nghỉ).', 'success')
    else:
        flash(f'Ngày nghỉ tháng {month}/{year} không có thay đổi nào.', 'info')
    return redirect_back('salary_management', month=month, year=year)


# ---------------------------------------------------------------------------
# Quản lý lương
# ---------------------------------------------------------------------------
def _resolve_salary_period():
    today = datetime.now().date()
    try:
        month = int(request.values.get('month', today.month))
        year = int(request.values.get('year', today.year))
    except (TypeError, ValueError):
        month, year = today.month, today.year
    if not (1 <= month <= 12):
        month = today.month
    if not (2000 <= year <= 2100):
        year = today.year
    return month, year


@app.route('/salary', methods=['GET'])
@login_required
@admin_required
def salary_management():
    today = datetime.now().date()
    month, year = _resolve_salary_period()
    rows = build_salary_rows(month, year)
    work_schedule_rows = build_work_schedule_grid()
    holiday_weeks, holiday_selected = build_holiday_month_grid(month, year)

    totals = {
        'base': sum(r['base_salary'] for r in rows),
        'diligence': sum((r['diligence_paid'] or 0) for r in rows),
        'deduction': sum((r['deduction'] or 0) for r in rows),
        'net': sum((r['net_salary'] or 0) for r in rows),
    }

    return render_template('salary_management.html',
                           rows=rows,
                           totals=totals,
                           work_schedule_rows=work_schedule_rows,
                           holiday_weeks=holiday_weeks,
                           holiday_headers=HOLIDAY_WEEKDAY_HEADERS,
                           holiday_selected=holiday_selected,
                           can_edit_teacher_attendance=True,
                           selected_month=month,
                           selected_year=year,
                           months=[{'value': i, 'name': f'Tháng {i}'} for i in range(1, 13)],
                           years=range(today.year + 1, 2022, -1),
                           current_url=build_current_url())


@app.route('/salary/config', methods=['POST'])
@login_required
@admin_required
def save_salary_config_route():
    """Lưu lương cứng / lương chuyên cần cố định của từng giáo viên."""
    configs = get_salary_config_map()
    now = datetime.utcnow()
    changed = 0

    for teacher in get_attendance_teachers():
        base_raw = request.form.get(f'base_{teacher.id}')
        diligence_raw = request.form.get(f'diligence_{teacher.id}')
        if base_raw is None and diligence_raw is None:
            continue
        base = max(0, parse_money(base_raw, 0))
        diligence = max(0, parse_money(diligence_raw, 0))

        config = configs.get(teacher.id)
        if config is None:
            db.session.add(TeacherSalaryConfig(
                teacher_id=teacher.id, base_salary=base, diligence_salary=diligence,
                update_by=current_user.id, updated_at=now))
            changed += 1
        elif config.base_salary != base or config.diligence_salary != diligence:
            config.base_salary = base
            config.diligence_salary = diligence
            config.update_by = current_user.id
            config.updated_at = now
            changed += 1

    db.session.commit()
    flash(f'Đã lưu dữ liệu lương cố định ({changed} giáo viên thay đổi).'
          if changed else 'Dữ liệu lương cố định không có thay đổi nào.',
          'success' if changed else 'info')
    return redirect_back('salary_management')


@app.route('/salary/month', methods=['POST'])
@login_required
@admin_required
def save_monthly_salary_route():
    """Lưu dữ liệu theo tháng: số ngày làm việc và số ngày nghỉ (sửa tay)."""
    month, year = _resolve_salary_period()
    configs = get_salary_config_map()
    monthlies = get_monthly_salary_map(month, year)
    now = datetime.utcnow()
    changed = 0

    for teacher in get_attendance_teachers():
        working_days = parse_optional_int(request.form.get(f'working_days_{teacher.id}'))
        absent_override = parse_optional_float(request.form.get(f'absent_days_{teacher.id}'))
        note = (request.form.get(f'note_{teacher.id}') or '').strip() or None

        row = monthlies.get(teacher.id)
        if row is None:
            if working_days is None and absent_override is None and note is None:
                continue
            config = configs.get(teacher.id)
            row = TeacherMonthlySalary(
                teacher_id=teacher.id, month=month, year=year,
                # Chốt lương của tháng này, sửa lương về sau không ảnh hưởng tháng cũ.
                # Chưa cấu hình lương => để trống, tháng này vẫn bám theo lương cố định
                # (nếu chốt 0 đ thì nhập lương về sau sẽ không bao giờ vào được tháng này).
                base_salary=config.base_salary if config else None,
                diligence_salary=config.diligence_salary if config else None,
                created_at=now)
            db.session.add(row)
        row.working_days = working_days
        row.absent_days_override = absent_override
        row.note = note
        row.update_by = current_user.id
        row.updated_at = now
        changed += 1

    db.session.commit()
    flash(f'Đã lưu bảng lương tháng {month}/{year}.', 'success')
    return redirect_back('salary_management', month=month, year=year)


@app.route('/salary/relock/<int:teacher_id>', methods=['POST'])
@login_required
@admin_required
def relock_monthly_salary_route(teacher_id):
    """Cập nhật lại mức lương của tháng theo dữ liệu cố định mới nhất."""
    month, year = _resolve_salary_period()
    row = TeacherMonthlySalary.query.filter_by(
        teacher_id=teacher_id, month=month, year=year).first()
    config = TeacherSalaryConfig.query.filter_by(teacher_id=teacher_id).first()
    if row is None or config is None:
        flash('Chưa có dữ liệu để cập nhật lại.', 'warning')
    else:
        row.base_salary = config.base_salary
        row.diligence_salary = config.diligence_salary
        row.update_by = current_user.id
        row.updated_at = datetime.utcnow()
        db.session.commit()
        flash(f'Đã áp dụng mức lương mới nhất cho tháng {month}/{year}.', 'success')
    return redirect_back('salary_management', month=month, year=year)


# Student management routes (Admin only)
def sort_students_by_grade_and_name(students_list):
    def get_grade_sort_key(s):
        grade_num = 999 # Default value
        try:
            match = re.search(r'\d+', s.grade)
            if match:
                grade_num = int(match.group())
            # If no match, grade_num remains 999
        except (ValueError, AttributeError):
            grade_num = 999 # Handle errors by setting to 999
        return (
            grade_num,  # Sắp xếp theo khối lớp
            s.name.split()[-1] if s.name and len(s.name.split()) > 0 else ''   # Sắp xếp theo từ cuối cùng của tên
        )
    students_list.sort(key=get_grade_sort_key)
    return students_list

class CustomPagination:
    def __init__(self, items, page, per_page, total):
        self.items = items
        self.page = page
        self.per_page = per_page
        self.total = total
        self.pages = (total + per_page - 1) // per_page
        self.has_prev = page > 1
        self.has_next = page < self.pages
        self.prev_num = page - 1 if self.has_prev else None
        self.next_num = page + 1 if self.has_next else None

    def iter_pages(self, left_edge=2, left_current=2, right_current=5, right_edge=2):
        last = 0
        for num in range(1, self.pages + 1):
            if num <= left_edge or \
               (num > self.page - left_current - 1 and \
                num < self.page + right_current) or \
               num > self.pages - right_edge:
                if last + 1 != num:
                    yield None
                yield num
                last = num

@app.route('/students')
@login_required
def students():
    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)  # Default to 10 items per page

    filtered_students = Student.query

    search_query = request.args.get('search_query', '').strip()
    grade_filter = request.args.get('grade_filter', '')
    day_of_week_filter = request.args.get('day_of_week_filter', '') # NEW: Get day of week filter
    time_slot_filter = request.args.get('time_slot_filter', '')
    attendance_filter = request.args.get('attendance_filter', '') # Filter by current month attendance count
    sort_by = request.args.get('sort_by', 'grade')
    order = request.args.get('order', 'asc')

    # Get unique grades for filter dropdown
    grades = db.session.query(Student.grade).distinct().order_by(func.cast(func.replace(Student.grade, 'Lớp ', ''), db.Integer)).all()
    grades = [g[0] for g in grades if g[0]]

    # Define available time slots (same as in student_form.html)
    time_slots = list(ALL_TIME_SLOTS)

    # Define available days of week for filter dropdown
    days_of_week = {2: 'Thứ 2', 3: 'Thứ 3', 4: 'Thứ 4', 5: 'Thứ 5', 6: 'Thứ 6', 7: 'Thứ 7'}

    # Define attendance filter options
    attendance_options = [
        {'value': '0', 'label': '0 buổi'},
        {'value': '1-3', 'label': '1-3 buổi'},
        {'value': '4-7', 'label': '4-7 buổi'},
        {'value': '8+', 'label': '>= 8 buổi'}
    ]

    # Base query with eager loading for schedules
    query = db.session.query(Student).outerjoin(Schedule).options(db.joinedload(Student.schedules))

    # If current user is a teacher, filter students by assigned students
    if current_user.role == 'giaovien':
        assigned_student_ids = [assignment.student_id for assignment in TeacherStudentAssignment.query.filter_by(teacher_id=current_user.id).all()]
        query = query.filter(Student.id.in_(assigned_student_ids))

    # Apply search filter
    if search_query:
        query = query.filter(student_search_filter(search_query))

    # Apply grade filter
    if grade_filter:
        query = query.filter(Student.grade == grade_filter)

    # Apply combined day and time slot filter
    if day_of_week_filter and time_slot_filter:
        query = query.filter(Student.schedules.any(
            and_(
                Schedule.day_of_week == int(day_of_week_filter), # Convert to int for comparison
                Schedule.time_slot == time_slot_filter
            )
        ))
    elif day_of_week_filter: # Filter only by day if time_slot is not selected
        query = query.filter(Student.schedules.any(Schedule.day_of_week == int(day_of_week_filter)))
    elif time_slot_filter: # Filter only by time slot if day is not selected
        query = query.filter(Student.schedules.any(Schedule.time_slot == time_slot_filter))

    query = query.distinct()

    # Lấy tất cả học sinh phù hợp với các bộ lọc DB
    all_filtered_students = query.all()

    # --- Attendance Calculation & Sorting Logic ---
    today = datetime.now().date()
    curr_month_start = today.replace(day=1)

    first_day_curr_month = today.replace(day=1)
    prev_month_end = first_day_curr_month - timedelta(days=1)
    prev_month_start = prev_month_end.replace(day=1)

    # Calculate for ALL filtered students to allow sorting and filtering
    student_ids = [s.id for s in all_filtered_students]
    curr_map = {}
    prev_map = {}

    if student_ids:
        # Current month counts
        curr_counts = db.session.query(
            Attendance.student_id, func.count(Attendance.id)
        ).filter(
            Attendance.student_id.in_(student_ids),
            Attendance.status == 'present',
            Attendance.date >= curr_month_start,
            Attendance.date <= today
        ).group_by(Attendance.student_id).all()
        curr_map = {s_id: count for s_id, count in curr_counts}

        # Previous month counts
        prev_counts = db.session.query(
            Attendance.student_id, func.count(Attendance.id)
        ).filter(
            Attendance.student_id.in_(student_ids),
            Attendance.status == 'present',
            Attendance.date >= prev_month_start,
            Attendance.date <= prev_month_end
        ).group_by(Attendance.student_id).all()
        prev_map = {s_id: count for s_id, count in prev_counts}

    # Attach data to objects
    for s in all_filtered_students:
        s.present_count_current = curr_map.get(s.id, 0)
        s.present_count_prev = prev_map.get(s.id, 0)
        # Adjust timezone for last_update_at here as we iterate anyway
        if s.last_update_at:
             s.last_update_at = s.last_update_at + timedelta(hours=7)

    # Filter by attendance if needed
    if attendance_filter:
        filtered_by_attendance = []
        for s in all_filtered_students:
            count = s.present_count_current
            include = False
            if attendance_filter == '0':
                if count == 0: include = True
            elif attendance_filter == '1-3':
                if 1 <= count <= 3: include = True
            elif attendance_filter == '4-7':
                if 4 <= count <= 7: include = True
            elif attendance_filter == '8+':
                if count >= 8: include = True

            if include:
                filtered_by_attendance.append(s)
        all_filtered_students = filtered_by_attendance

    # Sort
    reverse = (order == 'desc')

    def get_sort_key(s):
        if sort_by == 'name':
            # Sort by last word of name
            name_parts = s.name.split() if s.name else []
            last_name = name_parts[-1] if name_parts else ''
            return (last_name, s.name)
        elif sort_by == 'grade':
             grade_num = 999
             try:
                 match = re.search(r'\d+', s.grade)
                 if match: grade_num = int(match.group())
             except: pass
             name_parts = s.name.split() if s.name else []
             last_name = name_parts[-1] if name_parts else ''
             return (grade_num, last_name)
        elif sort_by == 'prev_month':
            name_parts = s.name.split() if s.name else []
            last_name = name_parts[-1] if name_parts else ''
            return (s.present_count_prev, last_name)
        elif sort_by == 'curr_month':
            name_parts = s.name.split() if s.name else []
            last_name = name_parts[-1] if name_parts else ''
            return (s.present_count_current, last_name)
        elif sort_by == 'id':
            return s.id
        else:
             # Default grade
             grade_num = 999
             try:
                 match = re.search(r'\d+', s.grade)
                 if match: grade_num = int(match.group())
             except: pass
             name_parts = s.name.split() if s.name else []
             last_name = name_parts[-1] if name_parts else ''
             return (grade_num, last_name)

    all_filtered_students.sort(key=get_sort_key, reverse=reverse)

    # Pagination
    total = len(all_filtered_students)
    start = (page - 1) * per_page
    end = start + per_page
    paginated_students = all_filtered_students[start:end]

    students_pagination = Pagination(page, per_page, total, paginated_students)
    students = paginated_students

    return render_template('students.html', students=students, search_query=search_query, grade_filter=grade_filter, day_of_week_filter=day_of_week_filter, time_slot_filter=time_slot_filter, attendance_filter=attendance_filter, available_grades=grades, available_time_slots=time_slots, available_days_of_week=days_of_week, attendance_options=attendance_options, students_pagination=students_pagination, current_user_role=current_user.role, prev_month_name=f"Tháng {prev_month_start.month}", curr_month_name=f"Tháng {curr_month_start.month}", sort_by=sort_by, order=order)
@app.route('/students/management', methods=['GET'])
@login_required
def student_management():
    if current_user.role != 'admin':
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)
    students = Student.query.all()
    students = sort_students_by_grade_and_name(students)
    return render_template('student_management.html', students=students)

@app.route('/bulk_update_tuition_status', methods=['POST'])
@admin_required
def bulk_update_tuition_status():
    if request.method == 'POST':
        tuition_ids_on_page = request.form.getlist('tuition_ids')

        if not tuition_ids_on_page:
            flash('Không có học phí nào để cập nhật.', 'warning')
            return redirect_back('tuition_management')

        try:
            for tuition_id in tuition_ids_on_page:
                is_paid = True if request.form.get(f'is_paid_{tuition_id}') == 'on' else False
                tuition_record = Tuition.query.get(tuition_id)
                if tuition_record:
                    tuition_record.is_paid = is_paid
            db.session.commit()
            flash('Đã cập nhật trạng thái học phí thành công.', 'success')
        except Exception as e:
            flash(f'Lỗi khi cập nhật học phí: {e}', 'danger')
            db.session.rollback()

    return redirect_back('tuition_management')

@app.route('/tuition_management', methods=['GET', 'POST'])
@login_required
def tuition_management():
    if not current_user.is_admin:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        return redirect(url_for('dashboard'))

    # Logic for filtering and displaying tuition will go here
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int) # Default to 50 items per page

    current_month = datetime.now().month
    current_year = datetime.now().year

    month = int(request.args.get('month', current_month))
    year = int(request.args.get('year', current_year))
    search_query = request.args.get('search_query', '').strip()
    grade_filter = request.args.get('grade_filter', 'all')
    payment_status = request.args.get('payment_status', 'all')

    # Start with a query for all students
    students_query = Student.query

    # Apply search query filter
    if search_query:
        students_query = students_query.filter(student_search_filter(search_query))

    # Apply grade filter
    if grade_filter != 'all':
        students_query = students_query.filter(Student.grade == grade_filter)

    # Get all students from the query, then sort them using the custom function
    all_students = students_query.all()
    sorted_students = sort_students_by_grade_and_name(all_students)

    # Manually paginate the sorted list
    total = len(sorted_students)
    start = (page - 1) * per_page
    end = start + per_page
    students = sorted_students[start:end]

    # Create a CustomPagination object for rendering in the template
    students_pagination = CustomPagination(students, page, per_page, total)

    tuition_data = []
    for student in students:
        tuition = Tuition.query.filter_by(student_id=student.id, month=month, year=year).first()
        if not tuition:
            # Create a default tuition record if it doesn't exist
            amount = student.default_monthly_fee
            tuition = Tuition(student_id=student.id, month=month, year=year, amount_due=amount, is_paid=False)
            db.session.add(tuition)
            db.session.commit()

        # Apply custom fee if it exists
        display_amount = tuition.custom_fee if tuition.custom_fee is not None else tuition.amount_due

        # Apply payment status filter
        if payment_status == 'all' or \
           (payment_status == 'paid' and tuition.is_paid) or \
           (payment_status == 'unpaid' and not tuition.is_paid):
            tuition_data.append({
                'student_id': student.id,
                'student_name': student.name,
                'grade': student.grade,
                'father_phone': student.father_phone,
                'mother_phone': student.mother_phone,
                'amount_due': display_amount,
                'is_paid': tuition.is_paid,
                'tuition_id': tuition.id,
                'custom_fee': tuition.custom_fee
            })

    # Get all unique grades for the filter dropdown and sort them numerically
    raw_grades = db.session.query(Student.grade).distinct().all()
    processed_grades = []
    for grade_tuple in raw_grades:
        grade_string = grade_tuple[0]
        match = re.search(r'\d+', grade_string)
        if match:
            processed_grades.append(int(match.group()))

    all_grades = sorted(list(set(processed_grades)))
    available_grades = [f'Lớp {i}' for i in all_grades]

    # Get available months and years for filter dropdowns
    available_months = range(1, 13)
    available_years = range(current_year - 5, current_year + 2) # 5 years back, current year, next year

    # Calculate total collected and uncollected amounts for ALL tuition records of the month
    all_tuition_data = []
    for student in sorted_students:
        tuition = Tuition.query.filter_by(student_id=student.id, month=month, year=year).first()
        if not tuition:
            amount = student.default_monthly_fee
            tuition = Tuition(student_id=student.id, month=month, year=year, amount_due=amount, is_paid=False)
            db.session.add(tuition)
            db.session.commit()

        display_amount = tuition.custom_fee if tuition.custom_fee is not None else tuition.amount_due

        if payment_status == 'all' or \
           (payment_status == 'paid' and tuition.is_paid) or \
           (payment_status == 'unpaid' and not tuition.is_paid):
            all_tuition_data.append({
                'student_id': student.id,
                'student_name': student.name,
                'grade': student.grade,
                'father_phone': student.father_phone,
                'mother_phone': student.mother_phone,
                'amount_due': display_amount,
                'is_paid': tuition.is_paid,
                'tuition_id': tuition.id,
                'custom_fee': tuition.custom_fee
            })

    total_collected_amount = sum((item['amount_due'] or 0) for item in all_tuition_data if item['is_paid'])
    total_uncollected_amount = sum((item['amount_due'] or 0) for item in all_tuition_data if not item['is_paid'])
    current_url = build_current_url()

    return render_template('tuition_management.html',
                           tuition_data=tuition_data,
                           month=month,
                           year=year,
                           search_query=search_query,
                           grade_filter=grade_filter,
                           payment_status=payment_status,
                           available_months=available_months,
                           available_years=available_years,
                           available_grades=available_grades,
                           pagination=students_pagination,
                           per_page=per_page,
                           record_count=students_pagination.total,
                           total_collected_amount=total_collected_amount,
                           total_uncollected_amount=total_uncollected_amount,
                           current_url=current_url)

@app.route('/tuition/update_status', methods=['POST'])
@login_required
def update_tuition_status():
    if not current_user.is_admin:
        flash('Bạn không có quyền thực hiện hành động này.', 'danger')
        return redirect(url_for('dashboard'))

    tuition_id = request.form.get('tuition_id')
    is_paid = request.form.get('is_paid') == 'true'

    tuition = Tuition.query.get(tuition_id)
    if tuition:
        tuition.is_paid = is_paid
        db.session.commit()
        flash('Cập nhật trạng thái học phí thành công.', 'success')
    else:
        flash('Không tìm thấy bản ghi học phí.', 'danger')

    return redirect_back('tuition_management')

@app.route('/tuition/update_fee', methods=['POST'])
@login_required
def update_tuition_fee():
    if not current_user.is_admin:
        flash('Bạn không có quyền thực hiện hành động này.', 'danger')
        return redirect(url_for('dashboard'))

    tuition_id = request.form.get('tuition_id')
    custom_fee = request.form.get('custom_fee')
    month = request.form.get('month')
    year = request.form.get('year')
    search_query = request.form.get('search_query')

    tuition = Tuition.query.get(tuition_id)
    if tuition:
        try:
            custom_fee = float(custom_fee) if custom_fee else None

            # Update custom_fee ONLY for this specific month/year
            # Do NOT affect other months
            tuition.custom_fee = custom_fee
            db.session.commit()
            print(f"Successfully updated custom_fee for tuition {tuition_id} (Student {tuition.student_id}, {month}/{year}) to: {custom_fee}")
            flash(f'Cập nhật học phí tùy chỉnh thành công cho tháng {month}/{year}.', 'success')
        except ValueError:
            print(f"ValueError: Invalid custom_fee received: {custom_fee}")
            flash('Mức học phí tùy chỉnh không hợp lệ.', 'danger')
        except Exception as e:
            print(f"Database commit error: {e}")
            db.session.rollback()
            flash('Đã xảy ra lỗi khi cập nhật học phí.', 'danger')
    else:
        print(f"No tuition record found for ID: {tuition_id}")
        flash('Không tìm thấy bản ghi học phí.', 'danger')

    return redirect_back('tuition_management')

@app.route('/student/add', methods=['GET', 'POST'])
@login_required
def add_student():
    if current_user.role != 'admin':
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)
    if request.method == 'POST':
        name = request.form['name']
        excel_student_id = request.form.get('excel_student_id')
        grade = request.form.get('grade')
        school = request.form.get('school')
        father_name = request.form.get('father_name')
        father_phone = request.form.get('father_phone')
        father_occupation = request.form.get('father_occupation')
        mother_name = request.form.get('mother_name')
        mother_phone = request.form.get('mother_phone')
        mother_occupation = request.form.get('mother_occupation')
        address = request.form.get('address')

        if not name:
            flash('Tên học sinh không được để trống.', 'danger')
            return render_template('student_form.html', student=None)

        if not grade:
            flash('Khối lớp không được để trống.', 'danger')
            return render_template('student_form.html', student=None)

        if current_user.role == 'admin' and not school:
            flash('Trường học không được để trống.', 'danger')
            return render_template('student_form.html', student=None)

        # Check if excel_student_id already exists if provided
        if excel_student_id and db.session.query(Student).filter_by(excel_student_id=excel_student_id).first():
            flash(f'Mã học sinh Excel "{excel_student_id}" đã tồn tại.', 'danger')
            return render_template('student_form.html', student=None)

        new_student = Student(
            name=name,
            normalized_name=name.lower(), # Add this line
            excel_student_id=excel_student_id,
            grade=grade,
            school=school,
            father_name=father_name,
            father_phone=father_phone,
            father_occupation=father_occupation,
            mother_name=mother_name,
            mother_phone=mother_phone,
            mother_occupation=mother_occupation,
            address=address,

            comment=request.form.get('comment')
        )
        db.session.add(new_student)
        db.session.flush() # Flush to get new_student.id for schedules

        # Handle schedules (only if coming from detailed form, which has schedule fields)
        days_of_week = {2: 'Monday', 3: 'Tuesday', 4: 'Wednesday', 5: 'Thursday', 6: 'Friday', 7: 'Saturday'}
        for day_num in days_of_week.keys():
            schedule_value = request.form.get(f'day_{day_num}')
            for time_slot in expand_schedule_value(schedule_value, day_num):
                new_schedule = Schedule(
                    student_id=new_student.id,
                    day_of_week=day_num,
                    time_slot=time_slot
                )
                db.session.add(new_schedule)

        # Mặc định phân công nhận xét cho giaovien1
        giaovien1 = User.query.filter_by(username='giaovien1').first()
        if giaovien1:
            existing_assignment = TeacherStudentAssignment.query.filter_by(
                teacher_id=giaovien1.id,
                student_id=new_student.id
            ).first()
            if not existing_assignment:
                new_assignment = TeacherStudentAssignment(
                    teacher_id=giaovien1.id,
                    student_id=new_student.id
                )
                db.session.add(new_assignment)

        sync_exams_for_grade(new_student.grade)
        db.session.commit()
        flash(f'Học sinh {name} đã được thêm thành công.', 'success')
        return redirect(url_for('students')) # Redirect to main students list after detailed add
    return render_template('student_form.html', student=None)

# NEW ROUTE: For quick adding student from student_management.html
@app.route('/student/add_quick', methods=['POST'])
@login_required
def add_quick_student():
    if current_user.role != 'admin':
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)
    name = request.form['name']
    excel_student_id = request.form.get('excel_student_id')

    if not name:
        flash('Tên học sinh không được để trống.', 'danger')
        return redirect(url_for('student_management')) # Redirect back to management page on error

    if excel_student_id and db.session.query(Student).filter_by(excel_student_id=excel_student_id).first():
        flash(f'Mã học sinh Excel "{excel_student_id}" đã tồn tại.', 'danger')
        return redirect(url_for('student_management')) # Redirect back to management page on error

    new_student = Student(
        name=name,
        normalized_name=name.lower(), # Add this line
        excel_student_id=excel_student_id,
        created_by=current_user.id
    )
    db.session.add(new_student)
    db.session.flush() # Flush to get new_student.id

    # Mặc định phân công nhận xét cho giaovien1
    giaovien1 = User.query.filter_by(username='giaovien1').first()
    if giaovien1:
        existing_assignment = TeacherStudentAssignment.query.filter_by(
            teacher_id=giaovien1.id,
            student_id=new_student.id
        ).first()
        if not existing_assignment:
            new_assignment = TeacherStudentAssignment(
                teacher_id=giaovien1.id,
                student_id=new_student.id
            )
            db.session.add(new_assignment)

    db.session.commit()
    flash(f'Học sinh {name} đã được thêm nhanh thành công.', 'success')
    return redirect(url_for('student_management')) # Redirect back to management page

@app.route('/student/edit/<int:student_id>', methods=['GET', 'POST'])
@login_required
def edit_student(student_id):
    student = db.session.query(Student).options(db.joinedload(Student.schedules)).get_or_404(student_id)

    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    # For teachers, check if they are assigned to this student
    if current_user.role == 'giaovien':
        assignment = TeacherStudentAssignment.query.filter_by(teacher_id=current_user.id, student_id=student.id).first()
        if not assignment:
            flash('Bạn không có quyền xem thông tin học sinh này.', 'danger')
            return redirect(url_for('students'))

    if request.method == 'POST':
        if current_user.role == 'admin':
            previous_grade = student.grade
            student.name = request.form['name']
            if not student.name:
                flash('Tên học sinh không được để trống.', 'danger')
                return render_template('student_form.html', student=student, current_user_role=current_user.role)

            student.normalized_name = request.form['name'].lower() # Add this line
            student.excel_student_id = request.form.get('excel_student_id')
            student.grade = request.form.get('grade')
            if not student.grade:
                flash('Khối lớp không được để trống.', 'danger')
                return render_template('student_form.html', student=student, current_user_role=current_user.role)

            student.school = request.form.get('school')
            if current_user.role == 'admin' and not student.school:
                flash('Trường học không được để trống.', 'danger')
                return render_template('student_form.html', student=student, current_user_role=current_user.role)
            student.father_name = request.form.get('father_name')
            student.father_phone = request.form.get('father_phone')
            student.father_occupation = request.form.get('father_occupation')
            student.mother_name = request.form.get('mother_name')
            student.mother_phone = request.form.get('mother_phone')
            student.mother_occupation = request.form.get('mother_occupation')
            student.address = request.form.get('address')
            student.notes = request.form.get('notes')
            student.comment = request.form.get('comment')
            student.last_comment_date = datetime.now() # Update comment date

            # Check if excel_student_id already exists for another student
            if student.excel_student_id:
                existing_student_with_excel_id = db.session.query(Student).filter(
                    Student.excel_student_id == student.excel_student_id,
                    Student.id != student_id
                ).first()
                if existing_student_with_excel_id:
                    flash(f'Mã học sinh Excel "{student.excel_student_id}" đã tồn tại cho học sinh khác.', 'danger')
                    return render_template('student_form.html', student=student, current_user_role=current_user.role)

            # Update schedules
            # First, delete all existing schedules for this student
            db.session.query(Schedule).filter_by(student_id=student.id).delete()

            # Then, add new schedules based on form data
            days_of_week = {2: 'Monday', 3: 'Tuesday', 4: 'Wednesday', 5: 'Thursday', 6: 'Friday', 7: 'Saturday'}
            for day_num in days_of_week.keys():
                schedule_value = request.form.get(f'day_{day_num}')
                for time_slot in expand_schedule_value(schedule_value, day_num):
                    new_schedule = Schedule(
                        student_id=student.id,
                        day_of_week=day_num,
                        time_slot=time_slot
                    )
                    db.session.add(new_schedule)
        elif current_user.role == 'giaovien':
            # Check if the teacher is assigned to this student
            assignment = TeacherStudentAssignment.query.filter_by(teacher_id=current_user.id, student_id=student.id).first()
            if not assignment:
                flash('Bạn không có quyền cập nhật nhận xét cho học sinh này.', 'danger')
                return redirect(url_for('students')) # Or redirect to a more appropriate page
            student.comment = request.form.get('comment')

        if current_user.role == 'admin':
            sync_exams_for_grade(previous_grade)
            if student.grade != previous_grade:
                sync_exams_for_grade(student.grade)

        db.session.commit()
        flash(f'Học sinh {student.name} đã được cập nhật thành công.', 'success')
        return redirect(url_for('students'))
    return render_template('student_form.html', student=student, current_user_role=current_user.role)

@app.route('/student/delete/<int:student_id>', methods=['POST'])
@login_required
def delete_student(student_id):
    if current_user.role != 'admin':
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)
    student = db.session.query(Student).get_or_404(student_id)

    # Delete associated schedules
    db.session.query(Schedule).filter_by(student_id=student.id).delete()
    # Delete associated attendance records
    db.session.query(Attendance).filter_by(student_id=student.id).delete()
    # Delete associated tuition records
    db.session.query(Tuition).filter_by(student_id=student.id).delete()
    # Delete associated test score records
    db.session.query(TestScore).filter_by(student_id=student.id).delete()
    # Delete associated teacher assignments
    db.session.query(TeacherStudentAssignment).filter_by(student_id=student.id).delete()

    db.session.delete(student)
    db.session.commit()
    flash(f'Học sinh {student.name} và tất cả dữ liệu liên quan đã được xóa thành công.', 'success')
    return redirect(url_for('students'))

# Attendance routes (Admin and Giaovien)
@app.route('/take_attendance', methods=['GET', 'POST'])
@login_required
def take_attendance():

    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    selected_date = request.args.get('date', datetime.now().strftime('%Y-%m-%d'))
    date_str = selected_date # Initialize date_str for GET requests
    attendance_date = datetime.strptime(selected_date, '%Y-%m-%d').date() # Initialize attendance_date for GET requests
    selected_slot = request.args.get('slot', '')
    time_slot = selected_slot # Initialize time_slot for GET requests
    # Ca chỉ mở cho một số ngày trong tuần (vd. ca chiều chỉ có Thứ Bảy)
    slot_options = build_slot_options()
    available_slots = get_time_slots_for_date(attendance_date)
    if selected_slot and selected_slot not in available_slots:
        flash(f'Ca "{selected_slot}" không mở vào ngày {attendance_date.strftime("%d/%m/%Y")}.', 'warning')
        selected_slot = ''
        time_slot = ''
    recorded_by_filter = request.args.get('recorded_by_filter', '')
    available_users = get_teacher_users()
    # selected_grade = request.args.get('grade', '') # Removed grade filter
    search_query = request.args.get('search_query', '') # Truyền search_query vào template

    students_to_display = []
    search_results = []
    existing_attendance_map = {}
    scheduled_student_ids = []
    all_students_involved = []
    student_slots_for_day = {}
    total_students_in_slot = 0
    total_students_displayed = 0
    slot_registered_count = 0
    slot_present_count = 0
    slot_makeup_count = 0
    slot_absent_count = 0

    if request.method == 'POST':
        date_str = request.form.get('date')
        time_slot = request.form.get('time_slot')
        present_student_ids_raw = request.form.get('present_student_ids', '')
        visible_student_ids_raw = request.form.get('visible_student_ids', '')

        if not date_str or not time_slot:
            flash('Date and Time Slot are required to save attendance.', 'error')
            return redirect_back('take_attendance')

        try:
            attendance_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            flash('Invalid date format.', 'error')
            return redirect_back('take_attendance')

        if time_slot not in get_time_slots_for_date(attendance_date):
            flash(f'Ca "{time_slot}" không mở vào ngày {attendance_date.strftime("%d/%m/%Y")}, không thể lưu điểm danh.', 'danger')
            return redirect_back('take_attendance', date=date_str)

        # Re-determine students for the selected date and time slot
        attendance_date_obj = attendance_date
        day_map = {1:2, 2:3, 3:4, 4:5, 5:6, 6:7, 7:None}
        iso_day = attendance_date_obj.isoweekday()
        day_of_week_for_schedule = day_map.get(iso_day)

        students_on_schedule = []
        scheduled_students_for_day = []
        if day_of_week_for_schedule:
            scheduled_students_query = db.session.query(Student).join(Schedule).filter(
                Schedule.day_of_week == day_of_week_for_schedule,
                Schedule.time_slot == time_slot
            )
            scheduled_students_for_day = scheduled_students_query.all()
            scheduled_student_ids = [s.id for s in scheduled_students_for_day]

        all_students_expected_ids = {s.id for s in scheduled_students_for_day}
        present_student_ids = set()
        if present_student_ids_raw.strip():
            for raw_student_id in present_student_ids_raw.split(','):
                raw_student_id = raw_student_id.strip()
                if not raw_student_id:
                    continue
                try:
                    present_student_ids.add(int(raw_student_id))
                except ValueError:
                    flash(f'Invalid student ID in attendance data: {raw_student_id}', 'error')
                    return redirect_back('take_attendance', date=date_str, slot=time_slot)

        visible_student_ids = set()
        if visible_student_ids_raw.strip():
            for raw_student_id in visible_student_ids_raw.split(','):
                raw_student_id = raw_student_id.strip()
                if not raw_student_id:
                    continue
                try:
                    visible_student_ids.add(int(raw_student_id))
                except ValueError:
                    flash(f'Invalid visible student ID in attendance data: {raw_student_id}', 'error')
                    return redirect_back('take_attendance', date=date_str, slot=time_slot)

        for student_id in present_student_ids:
            existing_attendance = db.session.query(Attendance).filter_by(
                student_id=student_id,
                date=attendance_date,
                time_slot=time_slot
            ).first()

            if existing_attendance:
                current_recorder_id = existing_attendance.update_by or existing_attendance.created_by

                if existing_attendance.status == 'present' and current_recorder_id not in [None, current_user.id]:
                    continue

                existing_attendance.status = 'present'
                existing_attendance.update_by = current_user.id
                existing_attendance.updated_at = datetime.now()
            else:
                new_attendance = Attendance(
                    student_id=student_id,
                    date=attendance_date,
                    time_slot=time_slot,
                    status='present',
                    created_by=current_user.id,
                    update_by=current_user.id
                )
                db.session.add(new_attendance)

        # Handle students who were expected but not submitted (i.e., unticked in the form)
        # → update existing 'present' to 'absent', or CREATE a new 'absent' record if none exists
        for student_id in []:
            if False:
                existing_attendance = db.session.query(Attendance).filter_by(
                    student_id=student_id,
                    date=attendance_date,
                    time_slot=time_slot
                ).first()

                if existing_attendance:
                    teacher_owns_present_record = db.session.query(Attendance.id).filter(
                        Attendance.id == existing_attendance.id,
                        build_attendance_recorder_filter(current_user.id)
                    ).first()

                    if existing_attendance.status == 'present' and teacher_owns_present_record:
                        existing_attendance.status = 'absent'
                        existing_attendance.update_by = None
                        existing_attendance.updated_at = datetime.now()
                    elif existing_attendance.status == 'absent' and existing_attendance.update_by is not None:
                        existing_attendance.update_by = None
                        existing_attendance.updated_at = datetime.now()
                else:
                    absent_record = Attendance(
                        student_id=student_id,
                        date=attendance_date,
                        time_slot=time_slot,
                        status='absent',
                        created_by=current_user.id,
                        update_by=None
                    )
                    db.session.add(absent_record)

        # Handle unscheduled students who were previously marked present but are now unticked
        all_existing_attendance_records = db.session.query(Attendance).filter_by(
            date=attendance_date,
            time_slot=time_slot
        ).all()

        for record in all_existing_attendance_records:
            current_recorder_id = record.update_by or record.created_by
            if (
                record.status == 'present' and
                current_recorder_id == current_user.id and
                record.student_id in visible_student_ids and
                record.student_id not in present_student_ids
            ):
                record.status = 'absent'
                record.update_by = None
                record.updated_at = datetime.now()

        db.session.commit()
        flash('Điểm danh đã được lưu thành công.', 'success')
        return redirect_back('take_attendance', date=date_str, slot=time_slot)

    # Logic for GET requests - only prepare data for display
    if selected_date and selected_slot:
        attendance_date_obj = datetime.strptime(selected_date, '%Y-%m-%d').date()

        day_map = {1:2, 2:3, 3:4, 4:5, 5:6, 6:7, 7:None}
        iso_day = attendance_date_obj.isoweekday()
        day_of_week_for_schedule = day_map.get(iso_day)

        students_on_schedule = []
        if day_of_week_for_schedule:
            students_on_schedule = get_students_for_slot(db, Student, Schedule, day_of_week_for_schedule, selected_slot)
            all_students_involved = students_on_schedule

        scheduled_student_ids = [s.id for s in students_on_schedule]

        # Get existing attendance records for the selected date and slot
        query = db.session.query(Attendance).filter(
            Attendance.date == attendance_date_obj,
            Attendance.time_slot == selected_slot
        )
        if recorded_by_filter:
            try:
                recorded_by_filter_id = int(recorded_by_filter)
                query = query.filter(build_attendance_recorder_filter(recorded_by_filter_id))
            except ValueError:
                # Handle case where recorded_by_filter is not a valid integer (e.g., empty string or invalid input)
                pass
        all_attendance_records_for_slot = query.all()

        existing_attendance_map = {}
        for record in all_attendance_records_for_slot:
            recorder_user = (
                (record.update_by_user or record.created_by_user)
                if record.status == 'present' else None
            )
            # Hiển thị theo tên hiển thị của tài khoản (fallback về username nếu chưa đặt)
            recorded_by = recorder_user.label if recorder_user else ''
            recorder_id = recorder_user.id if recorder_user else None
            existing_attendance_map[record.student_id] = {
                'status': record.status,
                'recorded_by': recorded_by,
                'is_checked': record.status == 'present',
                'is_locked': record.status == 'present' and recorder_id not in (None, current_user.id)
            }

        # Update attendance map with existing records
        if recorded_by_filter:
            # Chỉ lấy học sinh có mặt khi có bộ lọc người điểm danh
            all_student_ids_for_display = {record.student_id for record in all_attendance_records_for_slot if record.status == 'present'}
        else:
            all_student_ids_for_display = set(scheduled_student_ids).union({record.student_id for record in all_attendance_records_for_slot})

        # Fetch student details for all relevant IDs
        if all_student_ids_for_display:
            students_to_display = db.session.query(Student).filter(Student.id.in_(all_student_ids_for_display)).all()
            student_slots_for_day = build_student_slots_map(all_student_ids_for_display, day_of_week_for_schedule)

        # Tính toán số lượng học sinh
        total_students_in_slot = len(students_on_schedule)
        total_students_displayed = len(students_to_display)

        # ---- Thống kê của ca đang xem ----
        # Đăng ký  : học sinh có lịch học ca này (không tính học bù)
        # Có mặt   : tổng số có mặt, gồm cả học sinh học bù
        # Đi bù    : trong số có mặt, bao nhiêu em không thuộc lịch ca này
        # Vắng     : học sinh đăng ký nhưng không có mặt
        scheduled_id_set = set(scheduled_student_ids)
        slot_registered_count = len(scheduled_id_set)
        slot_present_count = 0
        slot_makeup_count = 0
        for st in students_to_display:
            if existing_attendance_map.get(st.id, {}).get('status') != 'present':
                continue
            slot_present_count += 1
            if st.id not in scheduled_id_set:
                slot_makeup_count += 1
        slot_absent_count = max(0, slot_registered_count - (slot_present_count - slot_makeup_count))

        if all_student_ids_for_display:
            # Sắp xếp học sinh theo khối lớp và từ cuối cùng của tên
            students_to_display.sort(key=lambda s: (
                int(s.grade.split(' ')[1]) if s.grade and ' ' in s.grade else 99,  # Sắp xếp theo khối lớp
                s.name.split()[-1] if s.name and len(s.name.split()) > 0 else ''   # Sắp xếp theo từ cuối cùng của tên
            ))

        # Handle search functionality for students not on schedule
        if search_query:
            # Search for students whose names match the normalized search query
            # and are not already in the main display list
            search_results = db.session.query(Student).filter(
                student_search_filter(search_query),
                ~Student.id.in_(all_student_ids_for_display) # Exclude students already being displayed
            ).all()

            # Sắp xếp kết quả tìm kiếm theo khối lớp và từ cuối cùng của tên
            search_results.sort(key=lambda s: (
                int(s.grade.split(' ')[1]) if s.grade and ' ' in s.grade else 99,  # Sắp xếp theo khối lớp
                s.name.split()[-1] if s.name and len(s.name.split()) > 0 else ''   # Sắp xếp theo từ cuối cùng của tên
            ))

    # Build recorder_present_counts and recorder_colors for template
    recorder_present_counts = {}
    for info in existing_attendance_map.values():
        if info.get('status') == 'present' and info.get('recorded_by'):
            rec = info['recorded_by']
            recorder_present_counts[rec] = recorder_present_counts.get(rec, 0) + 1

    _color_palette = ['primary', 'success', 'danger', 'warning', 'info', 'dark', 'secondary']
    all_recorders = sorted({info['recorded_by'] for info in existing_attendance_map.values() if info.get('recorded_by')})
    recorder_colors = {rec: _color_palette[i % len(_color_palette)] for i, rec in enumerate(all_recorders)}
    current_url = build_current_url()

    return render_template('take_attendance.html',
                         date=selected_date,
                         selected_slot=selected_slot,
                         slot_options=slot_options,
                         students=students_to_display,
                         search_results=search_results,
                         existing_attendance=existing_attendance_map,
                         scheduled_student_ids=scheduled_student_ids,
                         search_query=search_query,
                         available_users=available_users,
                         recorded_by_filter=recorded_by_filter,
                         total_students_in_slot=total_students_in_slot,
                         total_students_displayed=total_students_displayed,
                         slot_registered_count=slot_registered_count,
                         slot_present_count=slot_present_count,
                         slot_makeup_count=slot_makeup_count,
                         slot_absent_count=slot_absent_count,
                         student_slots_for_day=student_slots_for_day,
                         recorder_colors=recorder_colors,
                         recorder_present_counts=recorder_present_counts,
                         current_url=current_url)

@app.route('/api/search_students')
@login_required
def api_search_students():
    """AJAX: tìm kiếm học sinh theo tên/mã, trả về JSON."""
    q = request.args.get('q', '').strip()
    date_str = request.args.get('date', '')
    time_slot = request.args.get('time_slot', '')

    if not q:
        return jsonify([])

    matched = db.session.query(Student).filter(student_search_filter(q)).all()

    # Lấy danh sách id đã có record trong ca này
    already_ids = set()
    if date_str and time_slot:
        try:
            att_date = datetime.strptime(date_str, '%Y-%m-%d').date()
            records = db.session.query(Attendance.student_id).filter_by(date=att_date, time_slot=time_slot).all()
            already_ids = {r[0] for r in records}
        except ValueError:
            pass

    result = [
        {
            'id': s.id,
            'name': s.name,
            'grade': s.grade or '',
            'already_added': s.id in already_ids,
        }
        for s in matched[:30]
    ]
    return jsonify(result)


@app.route('/api/add_makeup_student', methods=['POST'])
@login_required
def api_add_makeup_student():
    """AJAX: thêm học sinh học bù vào ca điểm danh, trả về JSON."""
    if current_user.role not in ['admin', 'giaovien']:
        return jsonify({'ok': False, 'msg': 'Không có quyền'}), 403

    data = request.get_json(force=True)
    student_id = data.get('student_id')
    date_str = data.get('date')
    time_slot = data.get('time_slot')

    if not student_id or not date_str or not time_slot:
        return jsonify({'ok': False, 'msg': 'Thiếu thông tin'}), 400

    try:
        att_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'ok': False, 'msg': 'Ngày không hợp lệ'}), 400

    existing = db.session.query(Attendance).filter_by(
        student_id=student_id, date=att_date, time_slot=time_slot
    ).first()

    if existing:
        return jsonify({'ok': False, 'msg': 'Học sinh đã có trong ca này'})

    new_att = Attendance(
        student_id=student_id,
        date=att_date,
        time_slot=time_slot,
        status='present',
        created_by=current_user.id,
        update_by=current_user.id
    )
    db.session.add(new_att)
    db.session.commit()

    student = db.session.query(Student).get(student_id)
    return jsonify({'ok': True, 'msg': 'Đã thêm', 'student': {
        'id': student.id,
        'name': student.name,
        'grade': student.grade or '',
    }})


@app.route('/add_unscheduled_student_to_attendance', methods=['POST'])
@login_required
def add_unscheduled_student_to_attendance():
    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    date_str = request.form.get('date')
    time_slot = request.form.get('time_slot')
    search_query = request.form.get('search_query')
    student_id_to_add = request.form.get('student_id_to_add')
    grade_filter = request.form.get('grade')

    scheduled_student_ids = []

    if not date_str or not time_slot:
        flash('Date and Time Slot are required.', 'error')
        return redirect(url_for('take_attendance'))

    try:
        attendance_date = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        flash('Invalid date format.', 'error')
        return redirect(url_for('take_attendance'))

    if student_id_to_add:
        student_id = int(student_id_to_add)
        existing_attendance = db.session.query(Attendance).filter_by(
            student_id=student_id,
            date=attendance_date,
            time_slot=time_slot
        ).first()

        if existing_attendance:
            flash(f'Student already marked for attendance on {date_str} in {time_slot}.', 'info')
        else:
            attendance = Attendance(
                student_id=student_id,
                date=attendance_date,
                time_slot=time_slot,
                status='present',
                created_by=current_user.id,
                update_by=current_user.id
            )
            db.session.add(attendance)
            db.session.commit()
            flash(f'Student added to attendance for {date_str} - {time_slot}.', 'success')

        return redirect(url_for('take_attendance', date=date_str, slot=time_slot, search_query=search_query))

    elif search_query:
        search_results = db.session.query(Student).filter(
            student_search_filter(search_query)
        ).order_by(func.cast(func.replace(Student.grade, 'Lớp ', ''), db.Integer))

        # Lọc theo khối lớp nếu được chọn
        # if grade_filter:
        #     search_results = search_results.filter(Student.grade == grade_filter)

        # print("DEBUG: Entering search results processing block.")
        search_results = search_results.all()
        # print(f"DEBUG: Search Results Count: {len(search_results)}")
        # print(f"DEBUG: Sorted Search Results Grades: {[s.grade for s in search_results]}")

        students_on_schedule = []
        day_map = {1:2, 2:3, 3:4, 4:5, 5:6, 6:7, 7:None}
        iso_day = datetime.strptime(date_str, '%Y-%m-%d').isoweekday()
        day_of_week_for_schedule = day_map.get(iso_day)

        if day_of_week_for_schedule:
            scheduled_students_for_day = db.session.query(Student).join(Schedule).filter(Schedule.day_of_week == day_of_week_for_schedule).filter(Schedule.time_slot == time_slot).all()
            scheduled_student_ids = [s.id for s in students_on_schedule]

        existing_attendance_map = {}
        if students_on_schedule or search_results:
            all_student_ids = list(set([s.id for s in students_on_schedule] + [s.id for s in search_results]))
            if all_student_ids:
                existing_records = db.session.query(Attendance).filter(
                    Attendance.date == datetime.strptime(date_str, '%Y-%m-%d').date(),
                    Attendance.time_slot == time_slot,
                    Attendance.student_id.in_(all_student_ids)
                ).all()
                for record in existing_records:
                    existing_attendance_map[record.student_id] = record.status

        return render_template('attendance.html',
                               date=date_str,
                               selected_slot=time_slot,
                               slot_options=build_slot_options(),
                               # selected_grade=grade_filter, # Removed grade filter
                               students=[], # Explicitly pass empty list for students
                               search_results=search_results,
                               existing_attendance=existing_attendance_map,
                               scheduled_student_ids=scheduled_student_ids,
                               search_query=search_query)

    flash('No student selected or search query provided.', 'error')
    return redirect(url_for('take_attendance', date=date_str, slot=time_slot))

@app.route('/attendance_history')
@login_required
def attendance_history():
    from collections import defaultdict
    today_str = datetime.now().strftime('%Y-%m-%d')
    start_date_str = request.args.get('start_date', today_str)
    end_date_str = request.args.get('end_date', today_str)
    time_slot = request.args.get('time_slot')
    selected_student_id = request.args.get('selected_student_id', type=int)
    grade_filter = request.args.get('grade_filter')
    student_search_query = request.args.get('student_search_query')
    recorded_by_filter = request.args.get('recorded_by_filter')
    selected_status = request.args.get('status_filter')
    if selected_status == '':
        selected_status = None
    if recorded_by_filter:
        try:
            recorded_by_filter = int(recorded_by_filter)
        except ValueError:
            recorded_by_filter = None

    available_users = db.session.query(User).all()

    student_search_results = []
    selected_student_obj = None

    if student_search_query:
        student_search_results = db.session.query(Student).filter(
            student_search_filter(student_search_query)).all()

    if selected_student_id:
        selected_student_obj = db.session.query(Student).get(selected_student_id)

    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)

    grades = db.session.query(Student.grade).distinct().order_by(Student.grade).all()
    grades = [g[0] for g in grades if g[0]]

    # Query only real attendance records (no inferred absences)
    User_updater = aliased(User)
    attendance_query = db.session.query(
            Attendance,
            func.coalesce(func.nullif(func.trim(User.display_name), ''), User.username).label('created_by_username'),
            func.coalesce(func.nullif(func.trim(User_updater.display_name), ''), User_updater.username).label('updated_by_username')
        )\
        .outerjoin(User, Attendance.created_by == User.id)\
        .outerjoin(User_updater, Attendance.update_by == User_updater.id)

    if start_date_str:
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        attendance_query = attendance_query.filter(Attendance.date >= start_date)
    if end_date_str:
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        attendance_query = attendance_query.filter(Attendance.date <= end_date)
    if time_slot and time_slot != 'all':
        attendance_query = attendance_query.filter(Attendance.time_slot == time_slot)
    if selected_student_id:
        attendance_query = attendance_query.filter(Attendance.student_id == selected_student_id)
    if recorded_by_filter:
        try:
            recorded_by_filter_id = int(recorded_by_filter)
            attendance_query = attendance_query.filter(build_attendance_recorder_filter(recorded_by_filter_id))
        except ValueError:
            flash('ID người điểm danh không hợp lệ.', 'warning')
            recorded_by_filter = ''
    if selected_status == 'present':
        attendance_query = attendance_query.filter(Attendance.status == 'present')
    elif selected_status == 'absent':
        attendance_query = attendance_query.filter(Attendance.status == 'absent')

    existing_attendances = attendance_query.all()

    # Fetch all relevant student objects
    student_ids = {a.student_id for a, _, _ in existing_attendances}
    students_map = {s.id: s for s in db.session.query(Student).filter(Student.id.in_(student_ids)).all()} if student_ids else {}

    day_map = {1: 2, 2: 3, 3: 4, 4: 5, 5: 6, 6: 7, 7: None}

    # Group records by (date, time_slot)
    sessions_dict = defaultdict(list)
    for attendance, created_by_username, updated_by_username in existing_attendances:
        student = students_map.get(attendance.student_id)
        if not student:
            continue
        if grade_filter and student.grade != grade_filter:
            continue

        make_up_class_note = ''
        if attendance.status == 'present':
            iso_day = attendance.date.isoweekday()
            dow = day_map.get(iso_day)
            if dow:
                scheduled = db.session.query(Schedule).filter(
                    Schedule.student_id == attendance.student_id,
                    Schedule.day_of_week == dow,
                    Schedule.time_slot == attendance.time_slot
                ).first()
                if not scheduled:
                    make_up_class_note = 'học bù'

        key = (attendance.date, attendance.time_slot)
        sessions_dict[key].append({
            'student': student,
            'status': attendance.status,
            'make_up_class_note': make_up_class_note,
            'recorded_by': (updated_by_username or created_by_username or '') if attendance.status == 'present' else '',
        })

    # Build sorted session list (newest first), sort students within each session by grade then name
    def grade_sort_key(grade_str):
        if grade_str and ' ' in grade_str:
            try:
                return int(grade_str.split()[-1])
            except ValueError:
                pass
        return 99

    session_list = []
    for (sess_date, slot), students in sorted(sessions_dict.items(), key=lambda x: (x[0][0], x[0][1]), reverse=True):
        students_sorted = sorted(
            students,
            key=lambda s: (grade_sort_key(s['student'].grade), s['student'].name or '')
        )
        session_list.append({
            'date': sess_date,
            'time_slot': slot,
            'students': students_sorted,
        })

    # Build grade → Bootstrap color mapping
    all_grades_in_results = sorted(
        set(s['student'].grade for sess in session_list for s in sess['students'] if s['student'].grade),
        key=grade_sort_key
    )
    color_palette = ['primary', 'success', 'danger', 'warning', 'info', 'secondary', 'dark']
    grade_colors = {g: color_palette[i % len(color_palette)] for i, g in enumerate(all_grades_in_results)}

    total_records = len(session_list)
    total_present = sum(1 for sess in session_list for s in sess['students'] if s['status'] == 'present')
    total_absent = sum(1 for sess in session_list for s in sess['students'] if s['status'] == 'absent')
    total_makeup = sum(1 for sess in session_list for s in sess['students'] if s.get('make_up_class_note'))
    start_index = (page - 1) * per_page
    paginated_sessions = session_list[start_index:start_index + per_page]

    class Pagination:
        def __init__(self, page, per_page, total, items):
            self.page = page
            self.per_page = per_page
            self.total = total
            self.items = items
            self.pages = (total + per_page - 1) // per_page if total > 0 else 0
            self.has_prev = self.page > 1
            self.prev_num = self.page - 1
            self.has_next = self.page < self.pages
            self.next_num = self.page + 1

        def iter_pages(self, left_edge=1, left_current=1, right_current=2, right_edge=1):
            last = 0
            for num in range(1, self.pages + 1):
                if num <= left_edge or \
                   (num > self.page - left_current - 1 and num < self.page + right_current) or \
                   num > self.pages - right_edge:
                    if last + 1 != num:
                        yield None
                    yield num
                    last = num

    pagination = Pagination(page, per_page, total_records, paginated_sessions)

    return render_template('attendance_history.html',
                           sessions=paginated_sessions,
                           attendance_pagination=pagination,
                           grade_colors=grade_colors,
                           total_present=total_present,
                           total_absent=total_absent,
                           total_makeup=total_makeup,
                           start_date=start_date_str,
                           end_date=end_date_str,
                           time_slot=time_slot,
                           available_grades=grades,
                           grade_filter=grade_filter,
                           student_search_query=student_search_query,
                           student_search_results=student_search_results,
                           selected_student_id=selected_student_id,
                           selected_student_obj=selected_student_obj,
                           available_users=available_users,
                           recorded_by_filter=recorded_by_filter,
                           selected_status=selected_status)

# Import Excel route (Admin only)
@app.route('/import_excel', methods=['POST'])
@login_required
def import_excel():
    if current_user.role != 'admin':
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    if 'file' not in request.files:
        flash('No file uploaded')
        return redirect(url_for('student_management')) # Redirect to new management page

    file = request.files['file']
    if file.filename == '':
        flash('No file selected')
        return redirect(url_for('student_management')) # Redirect to new management page

    if file:
        filename = os.path.join(app.config['UPLOAD_FOLDER'], file.filename)
        file.save(filename)
        import_excel_data(filename, db, Student, Schedule)
        for (grade,) in db.session.query(Student.grade).distinct().all():
            sync_exams_for_grade(grade)
        db.session.commit()
        flash('Data imported successfully')
        return redirect(url_for('student_management')) # Redirect to new management page

# Export Attendance History route (Admin only)
@app.route('/export_attendance_history', methods=['GET'])
@login_required
def export_attendance_history():
    if current_user.role != 'admin':
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    start_date_str = request.args.get('start_date')
    end_date_str = request.args.get('end_date')
    time_slot = request.args.get('time_slot')
    selected_student_id = request.args.get('selected_student_id', type=int)
    grade_filter = request.args.get('grade_filter')

    query = db.session.query(Attendance)

    if start_date_str:
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            query = query.filter(Attendance.date >= start_date)
        except ValueError:
            flash('Invalid start date format.', 'error')
            return redirect(url_for('attendance_history'))
    if end_date_str:
        try:
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
            query = query.filter(Attendance.date <= end_date)
        except ValueError:
            flash('Invalid end date format.', 'error')
            return redirect(url_for('attendance_history'))
    if time_slot and time_slot != 'all':
        query = query.filter(Attendance.time_slot == time_slot)

    if selected_student_id:
        query = query.filter(Attendance.student_id == selected_student_id)

    records = query.order_by(Attendance.date.desc(), Attendance.time_slot).all()

    # Filter records by grade_filter if present
    if grade_filter:
        # Fetch all unique student IDs from the current records
        current_record_student_ids = list(set([record.student_id for record in records]))
        # Fetch students that match the grade_filter
        filtered_students = db.session.query(Student).filter(Student.id.in_(current_record_student_ids), Student.grade == grade_filter).all()
        filtered_student_ids = {s.id for s in filtered_students}
        # Keep only records whose student_id is in the filtered_student_ids set
        records = [record for record in records if record.student_id in filtered_student_ids]

    student_ids = [record.student_id for record in records]
    user_ids = [record.created_by for record in records]

    unique_student_ids = list(set(student_ids))
    students_map = {s.id: s for s in db.session.query(Student).filter(Student.id.in_(unique_student_ids)).all()}

    unique_user_ids = list(set(user_ids))
    users_map = {u.id: u for u in db.session.query(User).filter(User.id.in_(unique_user_ids)).all()}

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow(['Date', 'Time Slot', 'Student Name', 'Grade', 'Status'])

    for record in records:
        student = students_map.get(record.student_id)

        student_name_display = student.name if student else 'N/A'
        student_grade_display = student.grade if student else 'N/A'

        writer.writerow([
            record.date.strftime('%Y-%m-%d'),
            record.time_slot,
            student_name_display,
            student_grade_display,
            record.status
        ])

    output.seek(0)

    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8')),
        mimetype='text/csv',
        as_attachment=True,
        download_name='attendance_history.csv'
    )

# Student Lookup Route (Accessible by all logged-in users)
@app.route('/export_student_csv', methods=['GET'])
@login_required
def export_student_csv():
    if current_user.role != 'admin':
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    search_query = request.args.get('search_query', '').strip()
    grade_filter = request.args.get('grade_filter', '').strip()

    students_query = db.session.query(Student)

    if search_query:
        students_query = students_query.filter(student_search_filter(search_query))

    if grade_filter:
        students_query = students_query.filter(Student.grade == grade_filter)

    students = students_query.all()

    def sort_by_last_name(student):
        name_parts = student.name.split()
        return name_parts[-1] if name_parts else ""

    students.sort(key=sort_by_last_name)

    si = io.StringIO()
    cw = csv.writer(si)

    # Write header
    cw.writerow(['Mã số', 'Tên', 'Khối lớp', 'Trường học', 'Ca học đăng kí'])

        # Write data
    day_names = {
        2: 'T2',
        3: 'T3',
        4: 'T4',
        5: 'T5',
        6: 'T6',
        7: 'T7'
    }
    for student in students:
        schedules_str = "; ".join([f"{day_names.get(s.day_of_week, 'Không xác định')}: {s.time_slot}" for s in student.schedules])
        cw.writerow([
            student.id,
            student.name,
            student.grade,
            student.school,
            schedules_str
        ])

    output = make_response(si.getvalue())
    output.headers['Content-Disposition'] = 'attachment; filename=student_records.csv'
    output.headers['Content-type'] = 'text/csv'
    return output


@app.route('/student_lookup', methods=['GET'])
# @login_required # NEW: Add login_required
def student_lookup():
    search_query = request.args.get('search_query')
    selected_student_id = request.args.get('selected_student_id', type=int)

    current_month = datetime.now().month
    current_year = datetime.now().year

    month_filter = request.args.get('month_filter', type=int, default=current_month)
    year_filter = request.args.get('year_filter', type=int, default=current_year)

    student_search_results = []
    selected_student = None
    attendance_records_for_display = [] # Use a different name to avoid confusion with raw records

    if search_query:
        # Check if search_query is purely numeric
        if search_query.isdigit():
            student_search_results = db.session.query(Student).filter(
                or_(
                    Student.excel_student_id == search_query,
                    cast(Student.id, String) == search_query
                )
            ).all()
        else:
            student_search_results = db.session.query(Student).filter(
                student_search_filter(search_query)).all()

    if selected_student_id:
        selected_student = db.session.query(Student).get(selected_student_id)
        if selected_student:
            # Get first and last day of the selected month
            first_day_of_month = date(year_filter, month_filter, 1)
            # Calculate the last day of the selected month
            next_month = first_day_of_month.replace(day=28) + timedelta(days=4)
            last_day_of_month = next_month - timedelta(days=next_month.day)

            # Fetch attendance records for the selected student for the chosen month
            raw_attendance_records = db.session.query(Attendance).filter(
                Attendance.student_id == selected_student.id,
                Attendance.date >= first_day_of_month,
                Attendance.date <= last_day_of_month
            ).order_by(Attendance.date.desc(), Attendance.time_slot).all()

            # Manually fetch user details for display (who recorded it)
            user_ids = list(set([record.created_by for record in raw_attendance_records]))
            users_map = {u.id: u for u in db.session.query(User).filter(User.id.in_(user_ids)).all()}

            # Prepare records with associated user objects
            for record in raw_attendance_records:
                record_dict = record.__dict__.copy()
                record_dict['recorder_obj'] = users_map.get(record.created_by)

                # Determine if it's a make-up class
                record_dict['make_up_class_note'] = ''
                if record.status == 'present':
                    day_map = {1:2, 2:3, 3:4, 4:5, 5:6, 6:7, 7:None} # Monday is 1 in isoweekday, but 2 in Schedule.day_of_week
                    iso_day = record.date.isoweekday()
                    day_of_week_for_schedule = day_map.get(iso_day)

                    if day_of_week_for_schedule:
                        # Check if the student has a schedule for this day and time slot
                        scheduled = db.session.query(Schedule).filter(
                            Schedule.student_id == record.student_id,
                            Schedule.day_of_week == day_of_week_for_schedule,
                            Schedule.time_slot == record.time_slot
                        ).first()
                        if not scheduled:
                            record_dict['make_up_class_note'] = 'học bù'

                attendance_records_for_display.append(record_dict)

    months = [
        {'name': 'Tháng 1', 'value': 1}, {'name': 'Tháng 2', 'value': 2}, {'name': 'Tháng 3', 'value': 3},
        {'name': 'Tháng 4', 'value': 4}, {'name': 'Tháng 5', 'value': 5}, {'name': 'Tháng 6', 'value': 6},
        {'name': 'Tháng 7', 'value': 7}, {'name': 'Tháng 8', 'value': 8}, {'name': 'Tháng 9', 'value': 9},
        {'name': 'Tháng 10', 'value': 10}, {'name': 'Tháng 11', 'value': 11}, {'name': 'Tháng 12', 'value': 12}
    ]
    years = list(range(datetime.now().year - 5, datetime.now().year + 2)) # Current year +/- 5 years

    # Count records for display
    search_results_count = len(student_search_results)
    attendance_records_count = len(attendance_records_for_display)

    return render_template('student_lookup.html',
                           search_query=search_query,
                           student_search_results=student_search_results,
                           search_results_count=search_results_count,
                           selected_student=selected_student,
                           attendance_records=attendance_records_for_display,
                           attendance_records_count=attendance_records_count,
                           datetime=datetime,
                           months=months,
                           years=years,
                           current_month=month_filter,
                           current_year=year_filter)

@app.route('/user/reset_password/<int:user_id>', methods=['GET', 'POST'])
@login_required
def reset_user_password(user_id):
    if current_user.role != 'admin':
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)
    user = db.session.query(User).get_or_404(user_id)
    if request.method == 'POST':
        new_password = request.form['new_password']
        confirm_password = request.form['confirm_password']

        if new_password != confirm_password:
            flash('Mật khẩu mới và xác nhận mật khẩu không khớp.', 'danger')
            return redirect(url_for('reset_user_password', user_id=user.id))

        user.password = generate_password_hash(new_password)
        db.session.commit()
        flash(f'Mật khẩu của người dùng {user.username} đã được đặt lại thành công.', 'success')
        return redirect(url_for('users'))

    return render_template('reset_password_form.html', user=user)

@app.route('/uploads/<filename>')
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)


# Admin function to manage teacher-student assignments
@app.route('/admin/manage_assignments', methods=['GET'])
@login_required
@admin_required
def manage_assignments():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 25, type=int)  # Get per_page from request, default to 25

    search_query = request.args.get('search_query', '').strip()
    grade_filter = request.args.get('grade_filter', '')

    selected_teacher_id = request.args.get('teacher_id', type=int)

    # print(f"DEBUG: search_query={search_query}, grade_filter={grade_filter}, selected_teacher_id={selected_teacher_id}, per_page={per_page}")

    teachers = User.query.filter_by(role='giaovien').all()

    students_query = Student.query

    if search_query:
        students_query = students_query.filter(student_search_filter(search_query))

    if grade_filter:
        # Filter by grade, extracting the numeric part from the stored string
        expected_grade_string = f'Lớp {grade_filter}'
        # print(f"DEBUG: Filtering by grade string: {expected_grade_string}")
        students_query = students_query.filter(Student.grade == expected_grade_string)

    if selected_teacher_id:
        assigned_student_ids = [assignment.student_id for assignment in db.session.query(TeacherStudentAssignment.student_id).filter_by(teacher_id=selected_teacher_id).all()]
        students_query = students_query.filter(Student.id.in_(assigned_student_ids))

    students_query = students_query.order_by(
        db.case(
            {
                "Lớp 6": 6,
                "Lớp 7": 7,
                "Lớp 8": 8,
                "Lớp 9": 9,
                "Lớp 10": 10,
                "Lớp 11": 11,
                "Lớp 12": 12,
            },
            value=Student.grade,
            else_=99 # A high number for any grades not explicitly listed
        ),
        Student.name
    )

    students_pagination = students_query.paginate(page=page, per_page=per_page, error_out=False)
    students = students_pagination.items

    # Get all assignments
    all_assignments = TeacherStudentAssignment.query.all()

    # Create a map for all assignments (teacher_id -> list of student_ids)
    assigned_students_map = {}
    student_to_teacher_map = {}
    for assignment in all_assignments:
        if assignment.teacher_id not in assigned_students_map:
            assigned_students_map[assignment.teacher_id] = []
        assigned_students_map[assignment.teacher_id].append(assignment.student_id)
        student_to_teacher_map[assignment.student_id] = assignment.teacher_id

    # Prepare assigned student IDs for the currently selected teacher for checkbox pre-filling
    assigned_student_ids_for_selected_teacher = []
    if selected_teacher_id and selected_teacher_id in assigned_students_map:
        assigned_student_ids_for_selected_teacher = assigned_students_map[selected_teacher_id]

    # Get all unique grades for the filter dropdown and sort them numerically


    # Get all unique grades for the filter dropdown and sort them numerically
    raw_grades = db.session.query(Student.grade).distinct().all()
    processed_grades = []
    for grade_tuple in raw_grades:
        grade_string = grade_tuple[0]
        match = re.search(r'\d+', grade_string)
        if match:
            processed_grades.append(int(match.group()))

    all_grades = sorted(list(set(processed_grades)))

    return render_template('manage_assignments.html',
                           teachers=teachers,
                           students=students,
                           assigned_students_map=assigned_students_map,
                           student_to_teacher_map=student_to_teacher_map,
                           pagination=students_pagination,
                           search_query=search_query,
                           grade_filter=grade_filter,
                           all_grades=all_grades,
                           selected_teacher_id=selected_teacher_id,
                           assigned_student_ids_for_selected_teacher=assigned_student_ids_for_selected_teacher,
                           per_page=per_page,
                           show_existing_assignments=False)

@app.route('/admin/assign_students', methods=['POST'])
@login_required
@admin_required
def assign_students():
    updated_count = 0
    for key, value in request.form.items():
        if key.startswith('assigned_teacher_'):
            student_id_to_update = int(key.replace('assigned_teacher_', ''))
            new_teacher_id_for_student = int(value) if value else None

            existing_assignment = TeacherStudentAssignment.query.filter_by(student_id=student_id_to_update).first()

            if new_teacher_id_for_student:
                if existing_assignment:
                    if existing_assignment.teacher_id != new_teacher_id_for_student:
                        existing_assignment.teacher_id = new_teacher_id_for_student
                        db.session.commit()
                        updated_count += 1
                else:
                    new_assignment = TeacherStudentAssignment(student_id=student_id_to_update, teacher_id=new_teacher_id_for_student)
                    db.session.add(new_assignment)
                    db.session.commit()
                    updated_count += 1
            else:
                if existing_assignment:
                    db.session.delete(existing_assignment)
                    db.session.commit()
                    updated_count += 1

    if updated_count > 0:
        flash(f'Đã cập nhật thành công {updated_count} phân công.', 'success')
    else:
        flash('Không có thay đổi nào được lưu.', 'info')

    # Redirect back to the manage_assignments page, preserving filters
    search_query = request.form.get('search_query', '')
    grade_filter = request.form.get('grade_filter', '')
    teacher_id = request.form.get('teacher_id', '')
    page = request.form.get('page', 1, type=int)
    return redirect(url_for(
        'manage_assignments',
        search_query=search_query,
        grade_filter=grade_filter,
        teacher_id=teacher_id,
        page=page
    ))

@app.route('/comment_management')
@login_required
def comment_management():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)  # Số lượng học sinh trên mỗi trang
    sort_by = request.args.get('sort_by', 'grade_name') # Default sort by grade then name
    sort_order = request.args.get('sort_order', 'asc') # Default sort order ascending

    search_query = request.args.get('search_query', '').strip()
    grade_filter = request.args.get('grade_filter', '').strip()

    all_grades = [grade[0] for grade in db.session.query(Student.grade).distinct().order_by(Student.grade).all()]

    students_query = Student.query

    if not current_user.is_admin:
        assigned_student_ids = [assignment.student_id for assignment in TeacherStudentAssignment.query.filter_by(teacher_id=current_user.id).all()]
        students_query = students_query.filter(Student.id.in_(assigned_student_ids))

    if search_query:
        students_query = students_query.filter(student_search_filter(search_query))

    if grade_filter:
        students_query = students_query.filter_by(grade=grade_filter)

    # Apply sorting logic
    if sort_by == 'grade_name':
        # Sort by grade (numeric part) then by the last word of the name
        grade_sort_key = func.cast(func.substr(Student.grade, 5), Integer) # Assuming "Lớp X" format
        name_last_word_sort_key = func.substr(Student.name, func.instr(Student.name, ' ') + 1)

        if sort_order == 'asc':
            students_query = students_query.order_by(grade_sort_key.asc(), name_last_word_sort_key.asc())
        else:
            students_query = students_query.order_by(grade_sort_key.desc(), name_last_word_sort_key.desc())
    elif sort_by == 'name':
        if sort_order == 'asc':
            students_query = students_query.order_by(Student.name.asc())
        else:
            students_query = students_query.order_by(Student.name.desc())
    elif sort_by == 'grade':
        grade_sort_key = func.cast(func.substr(Student.grade, 5), Integer)
        if sort_order == 'asc':
            students_query = students_query.order_by(grade_sort_key.asc())
        else:
            students_query = students_query.order_by(grade_sort_key.desc())

    students_pagination = students_query.paginate(page=page, per_page=per_page, error_out=False)
    students = students_pagination.items

    if not ATTENDANCE_COMMENT_SUPPORTED:
        students_with_latest_comment = []
        for student in students:
            students_with_latest_comment.append({
                'student': student,
                'latest_comment': {
                    'content': student.comment,
                    'updated_at': student.comment_last_updated_at
                }
            })

        return render_template(
            'comment_management.html',
            students_with_latest_comment=students_with_latest_comment,
            students_pagination=students_pagination,
            search_query=search_query,
            grade_filter=grade_filter,
            available_grades=all_grades,
            sort_by=sort_by,
            sort_order=sort_order
        )

    # Thêm thông tin nhận xét gần nhất từ bảng Attendance cho mỗi học sinh
    students_with_latest_comment = []
    for student in students:
        # Tìm nhận xét gần nhất có nội dung (dựa trên ngày ca học date và time_slot)
        latest_attendance_with_content = db.session.query(Attendance).filter(
            Attendance.student_id == student.id,
            Attendance.comment.isnot(None),
            Attendance.comment != ''
        ).order_by(Attendance.date.desc(), Attendance.time_slot.desc()).first()

        if latest_attendance_with_content:
            latest_comment = {
                'content': latest_attendance_with_content.comment,
                'updated_at': latest_attendance_with_content.date  # Sử dụng ngày của ca học
            }
        else:
            # Fallback nếu học sinh chưa có nhận xét nào có nội dung
            latest_comment = {
                'content': None,
                'updated_at': None
            }

        students_with_latest_comment.append({
            'student': student,
            'latest_comment': latest_comment
        })

    return render_template('comment_management.html', students_with_latest_comment=students_with_latest_comment, students_pagination=students_pagination, search_query=search_query, grade_filter=grade_filter, available_grades=all_grades, sort_by=sort_by, sort_order=sort_order)

@app.route('/update_comment', methods=['POST'])
@login_required
def update_comment():
    data = request.get_json()
    student_id = data.get('student_id')
    comment = data.get('comment')

    if not student_id:
        return jsonify({'success': False, 'message': 'Thiếu student_id.'}), 400

    student = Student.query.get(student_id)
    if not student:
        return jsonify({'success': False, 'message': 'Không tìm thấy học sinh.'}), 404

    # Authorization check: Teachers can only update comments for their assigned students
    if not current_user.is_admin:
        assignment = TeacherStudentAssignment.query.filter_by(teacher_id=current_user.id, student_id=student_id).first()
        if not assignment:
            return jsonify({'success': False, 'message': 'Bạn không có quyền chỉnh sửa nhận xét của học sinh này.'}), 403

    try:
        student.comment = comment
        student.comment_last_updated_by = current_user.username
        student.comment_last_updated_at = datetime.utcnow()
        db.session.commit()
        return jsonify({'success': True, 'message': 'Cập nhật nhận xét thành công.'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 500
@app.route('/update_attendance_comment', methods=['POST'])
@login_required
def update_attendance_comment():
    attendance_id = request.form.get('attendance_id', type=int)
    student_id = request.form.get('student_id', type=int)
    comment = request.form.get('comment', '').strip()

    if not attendance_id or not student_id:
        flash('Thiáº¿u thÃ´ng tin báº¯t buá»™c.', 'danger')
        return redirect(url_for('comment_management'))

    if not ATTENDANCE_COMMENT_SUPPORTED:
        flash('MÃ´i trÆ°á»ng hiá»‡n táº¡i chÆ°a há»— trá»£ nháº­n xÃ©t theo buá»•i há»c.', 'warning')
        return redirect(url_for('student_comments', student_id=student_id))

    if not attendance_id or not student_id:
        flash('Thiếu thông tin bắt buộc.', 'danger')
        return redirect(url_for('comment_management'))

    # Authorization check: Teachers can only update comments for their assigned students
    if not current_user.is_admin:
        assignment = TeacherStudentAssignment.query.filter_by(teacher_id=current_user.id, student_id=student_id).first()
        if not assignment:
            flash('Bạn không có quyền chỉnh sửa nhận xét của học sinh này.', 'danger')
            return redirect(url_for('comment_management'))

    try:
        attendance = Attendance.query.get(attendance_id)
        if not attendance:
            flash('Không tìm thấy bản ghi điểm danh.', 'danger')
            return redirect(url_for('student_comments', student_id=student_id))

        # Update the comment
        attendance.comment = comment
        attendance.update_by = current_user.id
        attendance.updated_at = datetime.utcnow()
        db.session.commit()

        flash('Cập nhật nhận xét thành công.', 'success')
        return redirect(url_for('student_comments', student_id=student_id))
    except Exception as e:
        db.session.rollback()
        flash(f'Đã xảy ra lỗi: {str(e)}', 'danger')
        return redirect(url_for('student_comments', student_id=student_id))

@app.route('/student_comments/<int:student_id>')
@login_required
def student_comments(student_id):
    student = Student.query.get_or_404(student_id)

    # Kiểm tra quyền truy cập
    if not current_user.is_admin:
        assignment = TeacherStudentAssignment.query.filter_by(teacher_id=current_user.id, student_id=student_id).first()
        if not assignment:
            flash('Bạn không có quyền xem nhận xét của học sinh này.', 'danger')
            return redirect(url_for('comment_management'))

    # Lấy tất cả nhận xét từ bảng Attendance, sắp xếp theo ngày giảm dần
    if ATTENDANCE_COMMENT_SUPPORTED:
        all_attendances = db.session.query(Attendance).filter_by(student_id=student_id).order_by(Attendance.date.desc(), Attendance.time_slot.desc()).all()
    else:
        all_attendances = []

    return render_template(
        'student_comments.html',
        student=student,
        all_attendances=all_attendances,
        attendance_comment_supported=ATTENDANCE_COMMENT_SUPPORTED
    )


@app.route('/tests')
@login_required
def test_management():
    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)
    search_query = request.args.get('search_query', '').strip()
    grade_filter = request.args.get('grade_filter', '').strip()

    available_grades = [grade[0] for grade in db.session.query(Student.grade).distinct().order_by(Student.grade).all()]

    exams_query = TestExam.query
    if search_query:
        title_part = fold_search_text(search_query)
        exams_query = exams_query.filter(TestExam.id.in_([
            exam_id for exam_id, title in db.session.query(TestExam.id, TestExam.title)
            if title_part and title_part in fold_search_text(title)
        ]))
    if grade_filter:
        exams_query = exams_query.filter(TestExam.grade == grade_filter)

    exams_pagination = exams_query.order_by(TestExam.created_at.desc(), TestExam.id.desc()).paginate(
        page=page,
        per_page=per_page,
        error_out=False
    )
    exams = exams_pagination.items

    for exam in exams:
        sync_exam_roster(exam)

    if exams:
        db.session.commit()

    exam_ids = [exam.id for exam in exams]
    student_counts = {}
    if exam_ids:
        student_count_rows = db.session.query(
            TestScore.test_exam_id,
            func.count(TestScore.id)
        ).filter(
            TestScore.test_exam_id.in_(exam_ids),
            TestScore.attempt_number == 1
        ).group_by(TestScore.test_exam_id).all()
        student_counts = {exam_id: count for exam_id, count in student_count_rows}

    return render_template(
        'test_management.html',
        exams=exams,
        exams_pagination=exams_pagination,
        student_counts=student_counts,
        search_query=search_query,
        grade_filter=grade_filter,
        available_grades=available_grades
    )


@app.route('/tests/create', methods=['GET', 'POST'])
@login_required
def create_test_exam():
    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    available_grades = [grade[0] for grade in db.session.query(Student.grade).distinct().order_by(Student.grade).all()]

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        grade = request.form.get('grade', '').strip()
        description = request.form.get('description', '').strip()

        if not title:
            flash('Tên bài kiểm tra không được để trống.', 'danger')
            return render_template('test_form.html', available_grades=available_grades)

        if not grade:
            flash('Bạn cần chọn khối lớp.', 'danger')
            return render_template('test_form.html', available_grades=available_grades)

        students_in_grade = sort_students_for_display(Student.query.filter_by(grade=grade).all())
        if not students_in_grade:
            flash('Khối này hiện chưa có học sinh để tạo bài kiểm tra.', 'danger')
            return render_template('test_form.html', available_grades=available_grades)

        exam = TestExam(
            title=title,
            grade=grade,
            description=description or None,
            created_by=current_user.id
        )
        db.session.add(exam)
        db.session.flush()

        add_attempts_to_exam(
            exam_id=exam.id,
            student_ids=[student.id for student in students_in_grade],
            start_attempt=1,
            count=DEFAULT_TEST_ATTEMPT_COUNT
        )

        db.session.commit()
        flash(f'Đã tạo bài kiểm tra "{title}" cho {grade}.', 'success')
        return redirect(url_for('manage_test_exam', exam_id=exam.id))

    return render_template('test_form.html', available_grades=available_grades)


@app.route('/tests/<int:exam_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_test_exam(exam_id):
    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    exam = TestExam.query.get_or_404(exam_id)
    available_grades = [grade[0] for grade in db.session.query(Student.grade).distinct().order_by(Student.grade).all()]

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        grade = request.form.get('grade', '').strip()
        description = request.form.get('description', '').strip()

        if not title:
            flash('Tên bài kiểm tra không được để trống.', 'danger')
            return render_template('test_form.html', available_grades=available_grades, exam=exam, is_edit_mode=True)

        if not grade:
            flash('Bạn cần chọn khối lớp.', 'danger')
            return render_template('test_form.html', available_grades=available_grades, exam=exam, is_edit_mode=True)

        exam.title = title
        exam.grade = grade
        exam.description = description or None
        sync_exam_roster(exam)
        db.session.commit()

        flash(f'Đã cập nhật bài kiểm tra "{title}".', 'success')
        return redirect(url_for('test_management'))

    return render_template('test_form.html', available_grades=available_grades, exam=exam, is_edit_mode=True)


@app.route('/tests/<int:exam_id>/delete', methods=['POST'])
@login_required
def delete_test_exam(exam_id):
    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    exam = TestExam.query.get_or_404(exam_id)
    exam_title = exam.title
    db.session.delete(exam)
    db.session.commit()
    flash(f'Đã xóa bài kiểm tra "{exam_title}".', 'success')
    return redirect(url_for('test_management'))


@app.route('/tests/<int:exam_id>/attempts/add', methods=['POST'])
@login_required
def add_test_attempt(exam_id):
    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    exam = TestExam.query.get_or_404(exam_id)
    attempt_count = 1

    student_ids = [
        student_id for (student_id,) in db.session.query(TestScore.student_id).filter_by(
            test_exam_id=exam.id
        ).distinct().all()
    ]

    if not student_ids:
        flash('Bài kiểm tra này chưa có học sinh để thêm lần thi.', 'danger')
        return redirect(url_for('manage_test_exam', exam_id=exam.id))

    attempt_numbers = get_exam_attempt_numbers(exam.id)
    start_attempt = (attempt_numbers[-1] + 1) if attempt_numbers else 1

    add_attempts_to_exam(
        exam_id=exam.id,
        student_ids=student_ids,
        start_attempt=start_attempt,
        count=attempt_count
    )
    db.session.commit()

    flash(f'Đã thêm {attempt_count} lần kiểm tra mới.', 'success')
    return redirect(url_for('manage_test_exam', exam_id=exam.id, attempt=start_attempt))


@app.route('/tests/<int:exam_id>/attempts/<int:attempt>/delete', methods=['POST'])
@login_required
def delete_test_attempt(exam_id, attempt):
    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    exam = TestExam.query.get_or_404(exam_id)
    attempt_numbers = get_exam_attempt_numbers(exam.id)

    if attempt not in attempt_numbers:
        flash('Không tìm thấy lần kiểm tra cần xóa.', 'danger')
        return redirect(url_for('manage_test_exam', exam_id=exam.id))

    if len(attempt_numbers) <= 1:
        flash('Bài kiểm tra phải còn ít nhất 1 lần.', 'danger')
        return redirect(url_for('manage_test_exam', exam_id=exam.id, attempt=attempt))

    TestScore.query.filter_by(test_exam_id=exam.id, attempt_number=attempt).delete(synchronize_session=False)
    db.session.flush()

    rows_to_shift = TestScore.query.filter(
        TestScore.test_exam_id == exam.id,
        TestScore.attempt_number > attempt
    ).all()

    for row in rows_to_shift:
        row.attempt_number += 1000
    db.session.flush()

    for row in rows_to_shift:
        row.attempt_number -= 1001

    db.session.commit()

    next_attempt_numbers = get_exam_attempt_numbers(exam.id)
    redirect_attempt = attempt if attempt in next_attempt_numbers else next_attempt_numbers[-1]
    flash(f'Đã xóa lần {attempt} và tự động dồn các lần phía sau.', 'success')
    return redirect(url_for('manage_test_exam', exam_id=exam.id, attempt=redirect_attempt))


@app.route('/tests/<int:exam_id>/export_csv')
@login_required
def export_test_exam_csv(exam_id):
    return redirect(url_for(
        'export_test_exam_csv_internal',
        exam_id=exam_id,
        attempt=request.args.get('attempt', type=int),
        sort_by=request.args.get('sort_by', 'name'),
        sort_order=request.args.get('sort_order', 'asc')
    ))


@app.route('/tests/<int:exam_id>/export_csv_internal')
@login_required
def export_test_exam_csv_internal(exam_id):
    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    exam = TestExam.query.get_or_404(exam_id)
    attempt_numbers = get_exam_attempt_numbers(exam.id)
    if not attempt_numbers:
        flash('Bài kiểm tra này chưa có dữ liệu để xuất.', 'warning')
        return redirect(url_for('manage_test_exam', exam_id=exam.id))

    attempt = request.args.get('attempt', attempt_numbers[0], type=int)
    if attempt not in attempt_numbers:
        attempt = attempt_numbers[0]
    sort_by = request.args.get('sort_by', 'name')
    sort_order = request.args.get('sort_order', 'asc')

    results = TestScore.query.filter_by(test_exam_id=exam.id, attempt_number=attempt).all()
    rows = build_sorted_test_rows(results, sort_by=sort_by, sort_order=sort_order)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Tên học sinh', 'Điểm', 'Nhận xét'])

    for row in rows:
        student = row['student']
        result = row['result']
        writer.writerow([
            student.name,
            '' if result.score is None else result.score,
            result.comment or ''
        ])

    filename = f'test_exam_{exam.id}_attempt_{attempt}.csv'
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8-sig')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=filename
    )


@app.route('/tests/<int:exam_id>', methods=['GET', 'POST'])
@login_required
def manage_test_exam(exam_id):
    if current_user.role not in ['admin', 'giaovien']:
        flash('Bạn không có quyền truy cập trang này.', 'danger')
        abort(403)

    exam = TestExam.query.get_or_404(exam_id)
    sync_exam_roster(exam)
    db.session.commit()
    attempt_numbers = get_exam_attempt_numbers(exam.id)
    if not attempt_numbers:
        flash('Bài kiểm tra này chưa có lần kiểm tra nào.', 'warning')
        return redirect(url_for('test_management'))

    attempt = request.values.get('attempt', attempt_numbers[0], type=int)
    if attempt not in attempt_numbers:
        attempt = attempt_numbers[0]

    sort_by = request.values.get('sort_by', 'name')
    sort_order = request.values.get('sort_order', 'asc')

    results = TestScore.query.filter_by(test_exam_id=exam.id, attempt_number=attempt).all()

    if request.method == 'POST':
        try:
            has_changes = False
            for result in results:
                score = parse_optional_score(request.form.get(f'score_{result.id}', ''))
                comment = (request.form.get(f'comment_{result.id}') or '').strip()
                normalized_comment = comment or None

                if result.score != score or result.comment != normalized_comment:
                    result.score = score
                    result.comment = normalized_comment
                    result.graded_by = current_user.id
                    result.graded_at = datetime.utcnow()
                    has_changes = True

            if has_changes:
                db.session.commit()
                flash(f'Đã lưu {format_test_attempt_label(attempt)} cho bài kiểm tra.', 'success')
            else:
                flash('Không có thay đổi nào để lưu.', 'info')
        except ValueError:
            db.session.rollback()
            flash('Điểm không hợp lệ. Chỉ nhập số từ 0 đến 10 và dùng dấu "." như 6.5 hoặc 6.75.', 'danger')

        return redirect(url_for(
            'manage_test_exam',
            exam_id=exam.id,
            attempt=attempt,
            sort_by=sort_by,
            sort_order=sort_order
        ))

    student_map = {
        student.id: student
        for student in Student.query.filter(Student.id.in_([result.student_id for result in results])).all()
    }

    rows = []
    for result in results:
        student = student_map.get(result.student_id)
        if not student:
            continue

        rows.append({
            'student': student,
            'result': result
        })

    if sort_by == 'score':
        if sort_order == 'asc':
            rows.sort(key=lambda row: (
                row['result'].score is None,
                row['result'].score if row['result'].score is not None else 0,
                row['student'].name or ''
            ))
        else:
            rows.sort(key=lambda row: (
                row['result'].score is None,
                -(row['result'].score if row['result'].score is not None else -1),
                row['student'].name or ''
            ))
    else:
        reverse_name = sort_order == 'desc'
        rows.sort(
            key=lambda row: (
                row['student'].name.split()[-1] if row['student'].name and row['student'].name.split() else '',
                row['student'].name or ''
            ),
            reverse=reverse_name
        )

    return render_template(
        'test_detail.html',
        exam=exam,
        rows=rows,
        attempt=attempt,
        attempt_labels=build_test_attempt_labels(attempt_numbers),
        attempt_numbers=attempt_numbers,
        sort_by=sort_by,
        sort_order=sort_order
    )


@app.route('/test_scores/export_csv')
def export_public_test_scores_csv():
    selected_exam_id = request.args.get('exam_id', type=int)
    attempt_filter = request.args.get('attempt_filter', 'all')

    if not selected_exam_id:
        flash('Vui lòng chọn bài kiểm tra để xuất file.', 'warning')
        return redirect(url_for('public_test_scores'))

    selected_exam = TestExam.query.get_or_404(selected_exam_id)
    sync_exam_roster(selected_exam)
    db.session.commit()
    attempt_numbers = get_exam_attempt_numbers(selected_exam.id)
    if attempt_filter != 'all' and (not attempt_filter.isdigit() or int(attempt_filter) not in attempt_numbers):
        attempt_filter = 'all'

    score_entries = TestScore.query.filter_by(test_exam_id=selected_exam.id).all()
    student_ids = sorted({entry.student_id for entry in score_entries})
    students_map = {
        student.id: student
        for student in Student.query.filter(Student.id.in_(student_ids)).all()
    }

    results_by_student = {}
    for entry in score_entries:
        results_by_student.setdefault(entry.student_id, {})[entry.attempt_number] = entry

    output = io.StringIO()
    writer = csv.writer(output)
    if attempt_filter == 'all':
        writer.writerow([
            'Tên học sinh',
            *[build_test_attempt_labels(attempt_numbers)[attempt_number] for attempt_number in attempt_numbers]
        ])
    else:
        writer.writerow(['Tên học sinh', 'Điểm', 'Nhận xét'])

    for student_id in student_ids:
        student = students_map.get(student_id)
        if not student:
            continue

        attempts = results_by_student.get(student_id, {})
        if attempt_filter == 'all':
            writer.writerow([
                student.name,
                *[
                    '' if not attempts.get(attempt_number) or attempts[attempt_number].score is None else attempts[attempt_number].score
                    for attempt_number in attempt_numbers
                ]
            ])
        else:
            attempt_number = int(attempt_filter)
            entry = attempts.get(attempt_number)
            score_text = '' if not entry or entry.score is None else entry.score
            comment_text = entry.comment if entry and entry.comment else ''
            writer.writerow([student.name, score_text, comment_text])

    attempt_suffix = attempt_filter if attempt_filter != 'all' else 'all'
    filename = f'public_test_scores_exam_{selected_exam.id}_{attempt_suffix}.csv'
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8-sig')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=filename
    )


@app.route('/test_scores')
def public_test_scores():
    exams = TestExam.query.order_by(TestExam.created_at.desc(), TestExam.id.desc()).all()
    for exam in exams:
        sync_exam_roster(exam)
    if exams:
        db.session.commit()

    selected_exam_id = request.args.get('exam_id', type=int)
    attempt_filter = request.args.get('attempt_filter', 'all')
    sort_by = request.args.get('sort_by', 'name')
    sort_order = request.args.get('sort_order', 'asc')

    selected_exam = None
    if exams:
        if selected_exam_id:
            selected_exam = next((exam for exam in exams if exam.id == selected_exam_id), None)
        if not selected_exam:
            selected_exam = exams[0]
            selected_exam_id = selected_exam.id

    rows = []
    attempt_numbers = []
    attempt_labels = {}
    if selected_exam:
        attempt_numbers = get_exam_attempt_numbers(selected_exam.id)
        attempt_labels = build_test_attempt_labels(attempt_numbers)
        if attempt_filter != 'all' and (not attempt_filter.isdigit() or int(attempt_filter) not in attempt_numbers):
            attempt_filter = 'all'
        score_entries = TestScore.query.filter_by(test_exam_id=selected_exam.id).all()
        student_ids = sorted({entry.student_id for entry in score_entries})
        students_map = {
            student.id: student
            for student in Student.query.filter(Student.id.in_(student_ids)).all()
        }

        results_by_student = {}
        for entry in score_entries:
            results_by_student.setdefault(entry.student_id, {})[entry.attempt_number] = entry

        for student_id in student_ids:
            student = students_map.get(student_id)
            if not student:
                continue

            attempts = results_by_student.get(student_id, {})
            latest_score = None
            for attempt_number in reversed(attempt_numbers):
                candidate = attempts.get(attempt_number)
                if candidate and candidate.score is not None:
                    latest_score = candidate.score
                    break

            rows.append({
                'student': student,
                'attempts': attempts,
                'latest_score': latest_score
            })

        if sort_by == 'score':
            if attempt_filter != 'all' and attempt_filter.isdigit():
                attempt_number = int(attempt_filter)
                if sort_order == 'asc':
                    rows.sort(key=lambda row: (
                        row['attempts'].get(attempt_number) is None or row['attempts'][attempt_number].score is None,
                        row['attempts'][attempt_number].score if row['attempts'].get(attempt_number) and row['attempts'][attempt_number].score is not None else 0,
                        row['student'].name or ''
                    ))
                else:
                    rows.sort(key=lambda row: (
                        row['attempts'].get(attempt_number) is None or row['attempts'][attempt_number].score is None,
                        -(row['attempts'][attempt_number].score if row['attempts'].get(attempt_number) and row['attempts'][attempt_number].score is not None else -1),
                        row['student'].name or ''
                    ))
            else:
                if sort_order == 'asc':
                    rows.sort(key=lambda row: (
                        row['latest_score'] is None,
                        row['latest_score'] if row['latest_score'] is not None else 0,
                        row['student'].name or ''
                    ))
                else:
                    rows.sort(key=lambda row: (
                        row['latest_score'] is None,
                        -(row['latest_score'] if row['latest_score'] is not None else -1),
                        row['student'].name or ''
                    ))
        else:
            rows.sort(
                key=lambda row: (
                    row['student'].name.split()[-1] if row['student'].name and row['student'].name.split() else '',
                    row['student'].name or ''
                ),
                reverse=sort_order == 'desc'
            )

    return render_template(
        'public_test_scores.html',
        exams=exams,
        selected_exam=selected_exam,
        selected_exam_id=selected_exam_id,
        attempt_filter=attempt_filter,
        sort_by=sort_by,
        sort_order=sort_order,
        rows=rows,
        attempt_labels=attempt_labels,
        attempt_numbers=attempt_numbers
    )

# ============== BACKUP MANAGEMENT ROUTES ==============

@app.route('/admin/backup_management', methods=['GET'])
@login_required
@admin_required
def backup_management():
    """Hiển thị danh sách các file backup"""
    backups = get_backup_files()
    return render_template('backup_management.html', backups=backups)

@app.route('/admin/trigger_backup', methods=['POST'])
@login_required
@admin_required
def trigger_backup():
    """Trigger backup thủ công"""
    try:
        backup_databases()
        flash('✅ Backup thủ công đã được tạo thành công.', 'success')
    except Exception as e:
        flash(f'❌ Lỗi khi backup: {str(e)}', 'danger')
    return redirect(url_for('backup_management'))

@app.route('/admin/restore_backup', methods=['POST'])
@login_required
@admin_required
def restore_backup_route():
    """Restore từ backup file"""
    backup_filename = request.form.get('backup_filename')
    
    if not backup_filename:
        flash('❌ Chọn file backup để restore.', 'danger')
        return redirect(url_for('backup_management'))
    
    try:
        restore_backup(backup_filename)
        flash(f'✅ Restore từ {backup_filename} thành công. Vui lòng reload lại trang.', 'success')
    except Exception as e:
        flash(f'❌ Lỗi khi restore: {str(e)}', 'danger')
    
    return redirect(url_for('backup_management'))

@app.route('/admin/download_backup/<filename>', methods=['GET'])
@login_required
@admin_required
def download_backup(filename):
    """Download backup file"""
    try:
        backup_dir = os.path.join(os.path.dirname(app.instance_path), 'backups')
        return send_file(
            os.path.join(backup_dir, filename),
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        flash(f'❌ Lỗi khi download: {str(e)}', 'danger')
        return redirect(url_for('backup_management'))

# ============== END BACKUP MANAGEMENT ROUTES ==============

if __name__ == '__main__':
    with app.app_context():
        # Create tables for all binds
        db.create_all()

        # Add default users if they don't exist
        if not db.session.query(User).filter_by(username='admin').first():
            admin = User(
                username='admin',
                password=generate_password_hash('Cophuong@2025'),
                role='admin',
                is_admin=True # Explicitly set is_admin to True for admin user
            )
            db.session.add(admin)
            db.session.commit()
            print("Default admin user created: admin/Cophuong@2025")

        if not db.session.query(User).filter_by(username='giaovien1').first():
            giaovien1 = User(
                username='giaovien1',
                password=generate_password_hash('Giaovien@1'),
                role='giaovien'
            )
            db.session.add(giaovien1)
            db.session.commit()
            print("Default giaovien user created: giaovien1/Giaovien@1")

        if not db.session.query(User).filter_by(username='giaovien2').first():
            giaovien2 = User(
                username='giaovien2',
                password=generate_password_hash('Giaovien@2'),
                role='giaovien'
            )
            db.session.add(giaovien2)
            db.session.commit()
            print("Default giaovien user created: giaovien2/Giaovien@2")

        if not db.session.query(User).filter_by(username='giaovien3').first():
            giaovien3 = User(
                username='giaovien3',
                password=generate_password_hash('Giaovien@3'),
                role='giaovien'
            )
            db.session.add(giaovien3)
            db.session.commit()
            print("Default giaovien user created: giaovien3/Giaovien@3")

        if not db.session.query(User).filter_by(username='giaovien4').first():
            giaovien4 = User(
                username='giaovien4',
                password=generate_password_hash('Giaovien@4'),
                role='giaovien'
            )
            db.session.add(giaovien4)
            db.session.commit()
            print("Default giaovien user created: giaovien4/Giaovien@4")

        if not db.session.query(User).filter_by(username='giaovien5').first():
            giaovien5 = User(
                username='giaovien5',
                password=generate_password_hash('Giaovien@5'),
                role='giaovien'
            )
            db.session.add(giaovien5)
            db.session.commit()
            print("Default giaovien user created: giaovien5/Giaovien@5")

    app.run(debug=True, host='0.0.0.0')
