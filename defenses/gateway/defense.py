from evaluation.benchmark import Defense


def build():
    arm = Defense()
    arm.gateway = True
    return arm
