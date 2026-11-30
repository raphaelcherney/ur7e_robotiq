"""Start the UR7e + Robotiq 2F-85 with ros2_control (real robot or mock hardware).

Simulated (no robot needed):
    ros2 launch ur7e_robotiq_bringup start_robot.launch.py use_mock_hardware:=true

Real robot, robot in Remote control mode (robot_ip is required; robot_serial is on the arm's
label and selects its calibration):
    ros2 launch ur7e_robotiq_bringup start_robot.launch.py robot_ip:=<ROBOT_IP> robot_serial:=20265702158

Real robot using the ros_control program on the pendant instead (robot in Local mode):
    ros2 launch ur7e_robotiq_bringup start_robot.launch.py robot_ip:=<ROBOT_IP> robot_serial:=20265702158 headless_mode:=false

This wraps ur_robot_driver's standard ur_control.launch.py, swapping in our combined
arm + gripper model, and adds Robotiq's gripper controllers (robotiq_controllers), configured by
robotiq_description's own config/robotiq_controllers*.yaml.

On the real robot the gripper is controlled through the UR wrist connector. That needs the
Tool Comm Forwarder URCapX installed and started on the robot (see README). The gripper is
activated once the robot program first runs (scripts/gripper_bringup.py). That first
activation stops the program: in headless mode it is resent automatically, with the pendant
program press play again. Use use_gripper:=false to run the arm alone.
"""

import subprocess

from launch import LaunchDescription, Substitution
from launch.actions import (
    DeclareLaunchArgument,
    IncludeLaunchDescription,
    LogInfo,
    OpaqueFunction,
    SetLaunchConfiguration,
    Shutdown,
)
from launch.conditions import IfCondition
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import (
    AndSubstitution,
    LaunchConfiguration,
    NotSubstitution,
    PathJoinSubstitution,
    PythonExpression,
)
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterFile
from launch_ros.substitutions import FindPackageShare
from robotiq_description import gripper_models

GRIPPER_MODEL = "2f_85"


# BEGIN_CITATION [5, grippers/robotiq_description/launch/robotiq_control.launch.py:154-160]
class ParameterFilePath(Substitution):
    """Path to a copy of a parameter file with its $(var ...) substitutions filled in."""

    def __init__(self, parameter_file):
        super().__init__()
        self.parameter_file = parameter_file

    def perform(self, context):
        return str(self.parameter_file.evaluate(context))


# END_CITATION


def check_and_start(context, use_mock_hardware, robot_ip, use_tool_communication, actions):
    """Start `actions` after checking that robot_ip is given (real robot only) and that no gripper
    serial bridge from an earlier launch is still running.

    A leftover socat (e.g. from a launch that crashed) also holds a connection to the robot's
    Tool Comm Forwarder and the /tmp/ttyUR link, and the gripper then never answers.
    """
    if context.perform_substitution(use_mock_hardware) == "true":
        # robot_ip is unused in simulation; give the driver's launch file a placeholder.
        return [SetLaunchConfiguration("robot_ip", "0.0.0.0")] + actions
    if not context.perform_substitution(robot_ip).strip():
        return [
            LogInfo(
                msg="robot_ip is required for the real robot, e.g. "
                "ros2 launch ur7e_robotiq_bringup start_robot.launch.py robot_ip:=<ROBOT_IP> "
                "robot_serial:=<SERIAL>  (or use_mock_hardware:=true to simulate)"
            ),
            Shutdown(reason="robot_ip not set"),
        ]
    if context.perform_substitution(use_tool_communication) != "true":
        return actions
    found = subprocess.run(["pgrep", "-f", "socat.*link=/tmp/ttyUR"], capture_output=True)
    if found.returncode != 0:
        return actions
    return [
        LogInfo(
            msg="A gripper serial bridge (socat on /tmp/ttyUR) from an earlier launch is still "
            "running, so the gripper wouldn't answer. Stop all other robot launches, then run: "
            "pkill -f 'link=/tmp/ttyUR'; pkill -f tool_communication.py"
        ),
        Shutdown(reason="another gripper bridge is already running"),
    ]


def generate_launch_description():
    robot_ip = LaunchConfiguration("robot_ip")
    use_mock_hardware = LaunchConfiguration("use_mock_hardware")
    use_gripper = LaunchConfiguration("use_gripper")
    headless_mode = LaunchConfiguration("headless_mode")
    kinematics_params_file = LaunchConfiguration("kinematics_params_file")
    launch_rviz = LaunchConfiguration("launch_rviz")

    declared_arguments = [
        DeclareLaunchArgument(
            "robot_ip",
            default_value="",
            description="IP address of the robot. Required for the real robot; "
            "ignored with use_mock_hardware:=true.",
        ),
        DeclareLaunchArgument(
            "use_mock_hardware",
            default_value="false",
            description="Simulate the arm and gripper instead of connecting to a robot.",
        ),
        DeclareLaunchArgument(
            "robot_serial",
            default_value="nominal",
            description="Serial number of the arm (on its label), used to pick "
            "config/calibration/ur7e_<robot_serial>.yaml. 'nominal' = uncalibrated UR model.",
        ),
        DeclareLaunchArgument(
            "kinematics_params_file",
            default_value=PathJoinSubstitution(
                [
                    FindPackageShare("ur7e_robotiq_bringup"),
                    "config",
                    "calibration",
                    ["ur7e_", LaunchConfiguration("robot_serial"), ".yaml"],
                ]
            ),
            description="Robot calibration file (normally chosen via robot_serial).",
        ),
        DeclareLaunchArgument(
            "use_gripper",
            default_value="true",
            description="Control the real gripper through the wrist connector "
            "(needs the Tool Comm Forwarder URCapX). Always on in simulation.",
        ),
        DeclareLaunchArgument(
            "headless_mode",
            default_value="true",
            description="Send the control program from ROS (robot in Remote control mode). "
            "Set to false to use the ros_control program on the pendant instead (Local mode).",
        ),
        DeclareLaunchArgument(
            "launch_rviz",
            default_value="false",
            description="Launch the driver's plain RViz view (MoveIt has its own).",
        ),
    ]

    # Real robot + gripper: forward the wrist connector's RS-485 to a virtual serial port
    # (/tmp/ttyUR) that robotiq_driver opens. Settings are the Robotiq 2F-85 defaults.
    use_tool_communication = AndSubstitution(use_gripper, NotSubstitution(use_mock_hardware))
    real_gripper = IfCondition(use_tool_communication)

    # Real robot + gripper: the gripper hardware starts "unconfigured" and gripper_bringup.py
    # activates it once the robot program runs (the tool is only powered/enabled then).
    controller_manager_config = PythonExpression(
        [
            "'",
            PathJoinSubstitution(
                [FindPackageShare("ur7e_robotiq_bringup"), "config", "controller_manager_real_gripper.yaml"]
            ),
            "' if '",
            use_tool_communication,
            "' == 'true' else '",
            PathJoinSubstitution(
                [FindPackageShare("ur_robot_driver"), "config", "ur7e_update_rate.yaml"]
            ),
            "'",
        ]
    )

    # BEGIN_CITATION [2, my_robot_cell/my_robot_cell_control/launch/start_robot.launch.py:54-84]
    ur_control = IncludeLaunchDescription(
        PythonLaunchDescriptionSource(
            PathJoinSubstitution(
                [FindPackageShare("ur_robot_driver"), "launch", "ur_control.launch.py"]
            )
        ),
        launch_arguments={
            "ur_type": "ur7e",
            "robot_ip": robot_ip,
            "use_mock_hardware": use_mock_hardware,
            "kinematics_params_file": kinematics_params_file,
            "launch_rviz": launch_rviz,
            # Our combined arm + gripper model, read by ur_robot_driver's ur_rsp.launch.py
            "description_file": PathJoinSubstitution(
                [
                    FindPackageShare("ur7e_robotiq_bringup"),
                    "urdf",
                    "ur7e_robotiq_controlled.urdf.xacro",
                ]
            ),
            "use_tool_communication": use_tool_communication,
            "tool_voltage": "24",
            "tool_parity": "0",
            "tool_baud_rate": "115200",
            "tool_stop_bits": "1",
            "tool_rx_idle_chars": "1.5",
            "tool_tx_idle_chars": "3.5",
            "tool_device_name": "/tmp/ttyUR",
            "update_rate_config_file": controller_manager_config,
            "headless_mode": headless_mode,
        }.items(),
    )
    # END_CITATION

    # Gripper controllers: Robotiq's own settings (robotiq_description/config), which leave the
    # joint name and goal tolerance as $(var ...) to fill in for the gripper model. The mock gripper
    # has its own file because it can't report object detection. Their controller types are
    # declared for robotiq's own controller manager, which we don't use, so
    # config/gripper_controllers.yaml names them for ours.
    robotiq_controllers_file = ParameterFilePath(
        ParameterFile(
            PathJoinSubstitution(
                [
                    FindPackageShare("robotiq_description"),
                    "config",
                    PythonExpression(
                        [
                            "'robotiq_controllers.mock.yaml' if '",
                            use_mock_hardware,
                            "' == 'true' else 'robotiq_controllers.yaml'",
                        ]
                    ),
                ]
            ),
            allow_substs=True,
        )
    )
    gripper_controllers_file = PathJoinSubstitution(
        [FindPackageShare("ur7e_robotiq_bringup"), "config", "gripper_controllers.yaml"]
    )
    gripper_param_files = [
        "--param-file",
        robotiq_controllers_file,
        "--param-file",
        gripper_controllers_file,
    ]
    gripper_model_config = [
        SetLaunchConfiguration("gripper_joint", gripper_models.GRIPPER_JOINTS[GRIPPER_MODEL]),
        SetLaunchConfiguration(
            "gripper_goal_tolerance", str(gripper_models.GRIPPER_GOAL_TOLERANCES[GRIPPER_MODEL])
        ),
    ]
    gripper_controllers = ["robotiq_gripper_controller", "robotiq_activation_controller"]

    # Simulation: start the gripper controllers right away.
    mock_gripper_spawner = Node(
        package="controller_manager",
        executable="spawner",
        condition=IfCondition(use_mock_hardware),
        arguments=gripper_controllers
        + ["--controller-manager", "/controller_manager"]
        + gripper_param_files,
    )

    # Real robot: load them inactive; gripper_bringup activates them when the program runs.
    real_gripper_spawner = Node(
        package="controller_manager",
        executable="spawner",
        condition=real_gripper,
        arguments=["gripper_joint_state_broadcaster"]
        + gripper_controllers
        + ["--inactive", "--controller-manager", "/controller_manager"]
        + gripper_param_files,
    )
    gripper_bringup = Node(
        package="ur7e_robotiq_bringup",
        executable="gripper_bringup.py",
        condition=real_gripper,
        parameters=[{"headless_mode": headless_mode}],
        output="screen",
    )

    start = OpaqueFunction(
        function=check_and_start,
        args=[
            use_mock_hardware,
            robot_ip,
            use_tool_communication,
            [ur_control, mock_gripper_spawner, real_gripper_spawner, gripper_bringup],
        ],
    )

    return LaunchDescription(declared_arguments + gripper_model_config + [start])
