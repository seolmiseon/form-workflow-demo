import unittest
from collector_supervisor import RestartBudget
class SupervisorTests(unittest.TestCase):
    def test_restart_budget_stops_crash_storm(self):
        b=RestartBudget();self.assertEqual([b.permit(t) for t in [0,1,2,3,100]],[True,True,True,False,False])
    def test_restart_budget_recovers_after_window(self):
        b=RestartBudget();[b.permit(t) for t in [0,1,2]];self.assertTrue(b.permit(601))
if __name__=='__main__':unittest.main()
