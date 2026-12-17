from data import get_marks
from utils import average

for student in ["asha", "ravi"]:
    print(student, average(get_marks(student)))
